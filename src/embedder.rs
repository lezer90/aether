//! Ollama embedding client built on `reqwest` + `serde_json`.
//!
//! Uses `POST {host}/api/embeddings` with `{"model": ..., "prompt": ...}` (and
//! `POST {host}/api/embed` for batches on Ollama >= 0.3).
//! `nomic-embed-text` is trained with task prefixes, so documents are embedded as
//! `search_document: ...` and queries as `search_query: ...`. Prefixes are only
//! added for nomic models.

use reqwest::blocking::Client;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fmt;
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const MAX_INPUT_CHARS: usize = 8000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EmbeddingError {
    pub message: String,
    pub offline: bool,
}

impl EmbeddingError {
    pub fn new(message: impl Into<String>, offline: bool) -> Self {
        Self {
            message: message.into(),
            offline,
        }
    }
}

impl fmt::Display for EmbeddingError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for EmbeddingError {}

struct QueryCache {
    entries: Vec<(String, Vec<f32>)>,
}

impl QueryCache {
    fn new() -> Self {
        Self {
            entries: Vec::new(),
        }
    }

    fn get(&mut self, key: &str) -> Option<Vec<f32>> {
        if let Some(pos) = self.entries.iter().position(|(k, _)| k == key) {
            let entry = self.entries.remove(pos);
            let val = entry.1.clone();
            self.entries.push(entry);
            Some(val)
        } else {
            None
        }
    }

    fn insert(&mut self, key: String, val: Vec<f32>) {
        if let Some(pos) = self.entries.iter().position(|(k, _)| k == &key) {
            self.entries.remove(pos);
        }
        self.entries.push((key, val));
        if self.entries.len() > 256 {
            self.entries.remove(0);
        }
    }
}

pub struct OllamaEmbedder {
    pub host: String,
    pub model: String,
    pub timeout: f64,
    client: Client,
    query_cache: Mutex<QueryCache>,
    status: Mutex<(String, String, Option<Instant>)>,
    batch_supported: Mutex<Option<bool>>,
}

impl OllamaEmbedder {
    pub fn new(host: impl Into<String>, model: impl Into<String>, timeout: f64) -> Self {
        let host = host.into().trim_end_matches('/').to_string();
        let client = Client::builder().build().unwrap_or_else(|_| Client::new());
        Self {
            host,
            model: model.into(),
            timeout,
            client,
            query_cache: Mutex::new(QueryCache::new()),
            status: Mutex::new((
                "unknown".to_string(),
                "not checked yet".to_string(),
                None,
            )),
            batch_supported: Mutex::new(None),
        }
    }

    fn request(
        &self,
        path: &str,
        payload: Option<&Value>,
        timeout: Option<f64>,
    ) -> Result<Value, EmbeddingError> {
        let url = format!("{}{}", self.host, path);
        let dur = Duration::from_secs_f64(timeout.unwrap_or(self.timeout).max(0.1));
        let req = match payload {
            Some(body) => self
                .client
                .post(&url)
                .header("Content-Type", "application/json")
                .timeout(dur)
                .json(body),
            None => self
                .client
                .get(&url)
                .header("Content-Type", "application/json")
                .timeout(dur),
        };

        let resp = req.send().map_err(|exc| {
            EmbeddingError::new(
                format!("Ollama unreachable at {} ({})", self.host, exc),
                true,
            )
        })?;

        let status = resp.status();
        let body_text = resp.text().map_err(|exc| {
            EmbeddingError::new(
                format!("Ollama unreachable at {} ({})", self.host, exc),
                true,
            )
        })?;

        if !status.is_success() {
            let detail = serde_json::from_str::<Value>(&body_text)
                .ok()
                .and_then(|v| v.get("error").and_then(|e| e.as_str()).map(String::from))
                .unwrap_or_default();
            let detail_lower = detail.to_lowercase();
            if status.as_u16() == 404
                && detail_lower.contains("model")
                && detail_lower.contains("not found")
            {
                return Err(EmbeddingError::new(
                    format!(
                        "model '{}' is not installed - run: ollama pull {}",
                        self.model, self.model
                    ),
                    false,
                ));
            }
            let reason = if detail.is_empty() {
                status.canonical_reason().unwrap_or("error").to_string()
            } else {
                detail
            };
            return Err(EmbeddingError::new(
                format!("Ollama HTTP {}: {}", status.as_u16(), reason),
                false,
            ));
        }

        serde_json::from_str::<Value>(&body_text)
            .map_err(|_| EmbeddingError::new("Ollama returned invalid JSON", false))
    }

    fn prefix(&self, text: &str, kind: &str) -> String {
        if self.model.contains("nomic") {
            let p = if kind == "query" {
                "search_query: "
            } else {
                "search_document: "
            };
            format!("{}{}", p, text)
        } else {
            text.to_string()
        }
    }

    fn truncate_text(text: &str) -> String {
        text.trim().chars().take(MAX_INPUT_CHARS).collect()
    }

    /// Embed one text. `kind` is `"document"` or `"query"`.
    pub fn embed(&self, text: &str, kind: &str) -> Result<Vec<f32>, EmbeddingError> {
        let text = Self::truncate_text(text);
        if text.is_empty() {
            return Err(EmbeddingError::new("cannot embed empty text", false));
        }

        if kind == "query" {
            if let Ok(mut cache) = self.query_cache.lock() {
                if let Some(hit) = cache.get(&text) {
                    return Ok(hit);
                }
            }
        }

        let payload = json!({
            "model": self.model,
            "prompt": self.prefix(&text, kind),
        });
        let result = self.request("/api/embeddings", Some(&payload), None)?;

        let vec = parse_f32_vec(result.get("embedding")).ok_or_else(|| {
            let msg = result
                .get("error")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or("Ollama returned no embedding");
            EmbeddingError::new(msg, false)
        })?;

        self.set_status("online", &self.model);
        if kind == "query" {
            if let Ok(mut cache) = self.query_cache.lock() {
                cache.insert(text, vec.clone());
            }
        }
        Ok(vec)
    }

    /// Embed many texts. Uses Ollama's batch endpoint (`/api/embed`, Ollama >= 0.3)
    /// and falls back to `/api/embeddings` if unavailable.
    pub fn embed_many(
        &self,
        texts: &[String],
        kind: &str,
        batch_size: usize,
    ) -> Result<Vec<Vec<f32>>, EmbeddingError> {
        let cleaned: Vec<String> = texts.iter().map(|t| Self::truncate_text(t)).collect();
        if cleaned.iter().any(|t| t.is_empty()) {
            return Err(EmbeddingError::new("cannot embed empty text", false));
        }
        if cleaned.is_empty() {
            return Ok(Vec::new());
        }

        let batch_flag = self.batch_supported.lock().ok().and_then(|g| *g);
        if batch_flag != Some(false) {
            let chunk_len = batch_size.max(1);
            let mut out = Vec::with_capacity(cleaned.len());
            let mut batch_err: Option<EmbeddingError> = None;

            for batch in cleaned.chunks(chunk_len) {
                let inputs: Vec<String> = batch.iter().map(|t| self.prefix(t, kind)).collect();
                let payload = json!({
                    "model": self.model,
                    "truncate": true,
                    "input": inputs,
                });
                match self.request("/api/embed", Some(&payload), None) {
                    Ok(res) => {
                        let embs = res
                            .get("embeddings")
                            .and_then(|v| v.as_array())
                            .and_then(|arr| {
                                if arr.len() != batch.len() {
                                    return None;
                                }
                                arr.iter()
                                    .map(|item| parse_f32_vec(Some(item)))
                                    .collect::<Option<Vec<Vec<f32>>>>()
                            });
                        match embs {
                            Some(vecs) => out.extend(vecs),
                            None => {
                                let msg = res
                                    .get("error")
                                    .and_then(|v| v.as_str())
                                    .filter(|s| !s.is_empty())
                                    .unwrap_or("invalid batch response");
                                batch_err = Some(EmbeddingError::new(msg, false));
                                break;
                            }
                        }
                    }
                    Err(exc) => {
                        batch_err = Some(exc);
                        break;
                    }
                }
            }

            match batch_err {
                None => {
                    if let Ok(mut g) = self.batch_supported.lock() {
                        *g = Some(true);
                    }
                    self.set_status("online", &self.model);
                    return Ok(out);
                }
                Some(exc) => {
                    if exc.offline
                        || exc.message.contains("not installed")
                        || batch_flag == Some(true)
                    {
                        return Err(exc);
                    }
                    if let Ok(mut g) = self.batch_supported.lock() {
                        *g = Some(false);
                    }
                }
            }
        }

        let mut out = Vec::with_capacity(cleaned.len());
        for t in &cleaned {
            out.push(self.embed(t, kind)?);
        }
        Ok(out)
    }

    /// Probe Ollama. Returns `(state, detail)`; `state` is `online | offline | no-model | error`.
    pub fn check(&self) -> (String, String) {
        let tags = match self.request("/api/tags", None, Some(2.5)) {
            Ok(v) => v,
            Err(exc) => {
                let state = if exc.offline { "offline" } else { "error" };
                return self.set_status(state, &exc.message);
            }
        };

        let mut names = HashSet::new();
        if let Some(models) = tags.get("models").and_then(|v| v.as_array()) {
            for m in models {
                if let Some(name) = m.get("name").and_then(|n| n.as_str()) {
                    names.insert(name.to_string());
                }
            }
        }

        let wanted = if self.model.contains(':') {
            self.model.clone()
        } else {
            format!("{}:latest", self.model)
        };
        if names.contains(&wanted) || names.contains(&self.model) {
            self.set_status("online", &self.model)
        } else {
            self.set_status("no-model", &format!("run: ollama pull {}", self.model))
        }
    }

    pub fn is_available(&self) -> bool {
        self.check().0 == "online"
    }

    fn set_status(&self, state: &str, detail: &str) -> (String, String) {
        let pair = (state.to_string(), detail.to_string());
        if let Ok(mut g) = self.status.lock() {
            *g = (pair.0.clone(), pair.1.clone(), Some(Instant::now()));
        }
        pair
    }

    /// Last known status without doing any network I/O.
    pub fn status(&self) -> (String, String) {
        if let Ok(g) = self.status.lock() {
            (g.0.clone(), g.1.clone())
        } else {
            ("unknown".to_string(), "not checked yet".to_string())
        }
    }
}

impl Default for OllamaEmbedder {
    fn default() -> Self {
        Self::new("http://localhost:11434", "nomic-embed-text", 30.0)
    }
}

fn parse_f32_vec(val: Option<&Value>) -> Option<Vec<f32>> {
    let arr = val?.as_array()?;
    if arr.is_empty() {
        return None;
    }
    let mut out = Vec::with_capacity(arr.len());
    for v in arr {
        out.push(v.as_f64()? as f32);
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prefix_only_for_nomic() {
        let nomic = OllamaEmbedder::new("http://localhost:11434/", "nomic-embed-text", 30.0);
        assert_eq!(nomic.host, "http://localhost:11434");
        assert_eq!(nomic.prefix("hello", "document"), "search_document: hello");
        assert_eq!(nomic.prefix("hello", "query"), "search_query: hello");

        let other = OllamaEmbedder::new("http://localhost:11434", "mxbai-embed-large", 30.0);
        assert_eq!(other.prefix("hello", "document"), "hello");
        assert_eq!(other.prefix("hello", "query"), "hello");
    }

    #[test]
    fn empty_text_rejected() {
        let emb = OllamaEmbedder::default();
        let err = emb.embed("   \n\t ", "document").unwrap_err();
        assert!(!err.offline);
        assert!(err.message.contains("empty"));

        let err2 = emb
            .embed_many(&["ok".into(), "   ".into()], "document", 32)
            .unwrap_err();
        assert!(!err2.offline);
        assert!(err2.message.contains("empty"));
    }

    #[test]
    fn query_cache_lru_eviction() {
        let mut cache = QueryCache::new();
        for i in 0..260 {
            cache.insert(format!("k{i}"), vec![i as f32]);
        }
        assert_eq!(cache.entries.len(), 256);
        assert!(cache.get("k0").is_none());
        assert!(cache.get("k3").is_none());
        assert_eq!(cache.get("k4"), Some(vec![4.0]));
    }

    #[test]
    fn initial_status() {
        let emb = OllamaEmbedder::default();
        assert_eq!(
            emb.status(),
            ("unknown".to_string(), "not checked yet".to_string())
        );
    }
}

