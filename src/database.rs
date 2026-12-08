//! SQLite-backed semantic index (1:1 port of `aether/database.py`).
//!
//! One collection per embedding model (`aether_<model>`) so switching models can
//! never mix vectors of different dimensions. Each chunk stores metadata:
//! `path, name, line, category (code|notes|pdf|clipboard), source_type, mtime, size, chunk, timestamp`.
//!
//! Unchanged files (same mtime + size + chunking settings) are skipped on re-index.
//! If Ollama is offline, `AetherDB::search` falls back to a literal text match
//! so the app stays useful.

use crate::config::Config;
use crate::embedder::{EmbeddingError, OllamaEmbedder};
use crate::parser;
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha1::{Digest, Sha1};
use std::collections::{HashMap, HashSet};
use std::fmt;
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

pub const CATEGORIES: &[&str] = &["code", "notes", "pdf", "clipboard"];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchResult {
    pub id: String,
    pub text: String,
    pub path: String,
    pub line: usize,
    pub category: String,
    pub source_type: String,
    pub score: Option<f64>,
    #[serde(default)]
    pub timestamp: f64,
    #[serde(default)]
    pub extra: HashMap<String, Value>,
}

impl SearchResult {
    pub fn title(&self) -> String {
        if self.category == "clipboard" {
            let first = self
                .text
                .lines()
                .map(str::trim)
                .find(|ln| !ln.is_empty())
                .unwrap_or("");
            if first.is_empty() {
                "(clipboard)".to_string()
            } else {
                first.chars().take(80).collect()
            }
        } else {
            Path::new(&self.path)
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| self.path.clone())
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexOutcome {
    pub path: String,
    pub status: String, // indexed | unchanged | skipped | removed | failed
    pub chunks: usize,
    pub error: String,
}

impl IndexOutcome {
    fn new(path: String, status: &str) -> Self {
        Self {
            path,
            status: status.to_string(),
            chunks: 0,
            error: String::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DatabaseError(pub String);

impl fmt::Display for DatabaseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for DatabaseError {}

fn file_key(path: &str) -> String {
    let mut hasher = Sha1::new();
    hasher.update(path.as_bytes());
    let digest = hasher.finalize();
    hex_lower(&digest)[..16].to_string()
}

fn sha1_20(text: &str) -> String {
    let mut hasher = Sha1::new();
    hasher.update(text.as_bytes());
    let digest = hasher.finalize();
    hex_lower(&digest)[..20].to_string()
}

fn hex_lower(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut out, "{:02x}", b);
    }
    out
}

pub fn collection_name(model: &str) -> String {
    let mut slug = String::with_capacity(model.len());
    let mut last_dash = false;
    for ch in model.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
            slug.push(ch.to_ascii_lowercase());
            last_dash = false;
        } else if !last_dash {
            slug.push('-');
            last_dash = true;
        }
    }
    let trimmed = slug.trim_matches(|c| c == '-' || c == '_');
    let base = if trimmed.is_empty() {
        "default"
    } else {
        trimmed
    };
    format!("aether_{}", base).chars().take(60).collect()
}

fn abs_path(path: &Path) -> String {
    let joined = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("/"))
            .join(path)
    };
    let mut out = PathBuf::new();
    for comp in joined.components() {
        match comp {
            Component::RootDir => out.push("/"),
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(s) => out.push(s),
            Component::Prefix(p) => out.push(p.as_os_str()),
        }
    }
    out.to_string_lossy().into_owned()
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn mtime_secs(meta: &fs::Metadata) -> f64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn encode_embedding(vec: &[f32]) -> Vec<u8> {
    let mut bytes = Vec::with_capacity(vec.len() * 4);
    for &v in vec {
        bytes.extend_from_slice(&v.to_le_bytes());
    }
    bytes
}

fn decode_embedding(bytes: &[u8]) -> Vec<f32> {
    bytes
        .chunks_exact(4)
        .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
        .collect()
}

fn cosine_similarity(a: &[f32], b: &[f32]) -> f64 {
    if a.len() != b.len() || a.is_empty() {
        return 0.0;
    }
    let mut dot = 0.0f64;
    let mut na = 0.0f64;
    let mut nb = 0.0f64;
    for (&x, &y) in a.iter().zip(b.iter()) {
        let xf = x as f64;
        let yf = y as f64;
        dot += xf * yf;
        na += xf * xf;
        nb += yf * yf;
    }
    let denom = na.sqrt() * nb.sqrt();
    if denom == 0.0 {
        return 0.0;
    }
    (dot / denom).clamp(0.0, 1.0)
}

struct ExistingMeta {
    mtime: f64,
    size: i64,
    settings: String,
}

pub struct AetherDB {
    pub embedder: Arc<OllamaEmbedder>,
    pub chunk_size: usize,
    pub chunk_overlap: usize,
    pub max_file_bytes: usize,
    pub max_pdf_bytes: usize,
    pub batch_size: usize,
    collection: String,
    conn: Mutex<Option<Connection>>,
}

impl AetherDB {
    pub fn new(
        db_dir: &Path,
        embedder: Arc<OllamaEmbedder>,
        chunk_size: usize,
        chunk_overlap: usize,
        max_file_bytes: usize,
        max_pdf_bytes: usize,
        batch_size: usize,
    ) -> Result<Self, DatabaseError> {
        fs::create_dir_all(db_dir)
            .map_err(|e| DatabaseError(format!("failed to create db dir: {}", e)))?;
        let db_path = db_dir.join("aether_index.sqlite3");
        let conn = Connection::open(&db_path)
            .map_err(|e| DatabaseError(format!("sqlite open failed: {}", e)))?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA synchronous=NORMAL;
             PRAGMA busy_timeout=5000;
             CREATE TABLE IF NOT EXISTS chunks (
                 collection TEXT NOT NULL,
                 id TEXT NOT NULL,
                 path TEXT NOT NULL,
                 name TEXT NOT NULL,
                 line INTEGER NOT NULL,
                 category TEXT NOT NULL,
                 source_type TEXT NOT NULL,
                 mtime REAL NOT NULL,
                 size INTEGER NOT NULL,
                 chunk INTEGER NOT NULL,
                 timestamp REAL NOT NULL,
                 settings TEXT NOT NULL,
                 document TEXT NOT NULL,
                 embedding BLOB NOT NULL,
                 PRIMARY KEY (collection, id)
             );
             CREATE INDEX IF NOT EXISTS idx_chunks_col_path ON chunks(collection, path);
             CREATE INDEX IF NOT EXISTS idx_chunks_col_cat ON chunks(collection, category);",
        )
        .map_err(|e| DatabaseError(format!("sqlite init failed: {}", e)))?;

        let collection = collection_name(&embedder.model);
        Ok(Self {
            embedder,
            chunk_size,
            chunk_overlap,
            max_file_bytes,
            max_pdf_bytes,
            batch_size,
            collection,
            conn: Mutex::new(Some(conn)),
        })
    }

    pub fn from_config(
        cfg: &Config,
        embedder: Option<Arc<OllamaEmbedder>>,
    ) -> Result<Self, DatabaseError> {
        let v = &cfg.values;
        let emb = embedder.unwrap_or_else(|| {
            Arc::new(OllamaEmbedder::new(
                &v.ollama_host,
                &v.embed_model,
                v.request_timeout_s,
            ))
        });
        Self::new(
            Path::new(&v.chroma_path),
            emb,
            v.chunk_size.max(1) as usize,
            v.chunk_overlap.max(0) as usize,
            (v.max_file_size_mb * 1024.0 * 1024.0) as usize,
            (v.max_pdf_size_mb * 1024.0 * 1024.0) as usize,
            v.embed_batch_size.max(1) as usize,
        )
    }

    pub fn close(&self) {
        if let Ok(mut g) = self.conn.lock() {
            *g = None;
        }
    }

    fn settings_sig(&self) -> String {
        format!("{}/{}", self.chunk_size, self.chunk_overlap)
    }

    fn existing_meta(&self, path: &str) -> Option<ExistingMeta> {
        let g = self.conn.lock().ok()?;
        let conn = g.as_ref()?;
        conn.query_row(
            "SELECT mtime, size, settings FROM chunks WHERE collection = ?1 AND path = ?2 LIMIT 1",
            params![&self.collection, path],
            |row| {
                Ok(ExistingMeta {
                    mtime: row.get(0)?,
                    size: row.get(1)?,
                    settings: row.get(2)?,
                })
            },
        )
        .optional()
        .ok()
        .flatten()
    }

    pub fn count(&self) -> usize {
        let Ok(g) = self.conn.lock() else {
            return 0;
        };
        let Some(conn) = g.as_ref() else {
            return 0;
        };
        conn.query_row(
            "SELECT COUNT(*) FROM chunks WHERE collection = ?1",
            params![&self.collection],
            |row| row.get::<_, i64>(0),
        )
        .unwrap_or(0)
        .max(0) as usize
    }

    pub fn is_indexed(&self, path: &Path) -> bool {
        let p = abs_path(path);
        self.existing_meta(&p).is_some()
    }


    pub fn upsert_file(&self, path: &Path, force: bool) -> Result<IndexOutcome, EmbeddingError> {
        let path_str = abs_path(path);
        let abs_p = Path::new(&path_str);
        let Some(category) = parser::classify(abs_p) else {
            let mut o = IndexOutcome::new(path_str, "skipped");
            o.error = "unsupported type".to_string();
            return Ok(o);
        };

        let meta = match fs::metadata(abs_p) {
            Ok(m) => m,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                self.delete_file(abs_p);
                return Ok(IndexOutcome::new(path_str, "removed"));
            }
            Err(e) => {
                let mut o = IndexOutcome::new(path_str, "failed");
                o.error = e.to_string();
                return Ok(o);
            }
        };

        let mtime = mtime_secs(&meta);
        let size = meta.len() as i64;
        if !force {
            if let Some(prev) = self.existing_meta(&path_str) {
                if (prev.mtime - mtime).abs() < 1e-6
                    && prev.size == size
                    && prev.settings == self.settings_sig()
                {
                    return Ok(IndexOutcome::new(path_str, "unchanged"));
                }
            }
        }

        let chunks = match parser::parse_file(
            abs_p,
            self.chunk_size,
            self.chunk_overlap,
            self.max_file_bytes,
            self.max_pdf_bytes,
        ) {
            Ok(c) => c,
            Err(e) => {
                let mut o = IndexOutcome::new(path_str, "failed");
                o.error = e.0;
                return Ok(o);
            }
        };

        if chunks.is_empty() {
            self.delete_file(abs_p);
            let mut o = IndexOutcome::new(path_str, "skipped");
            o.error = "empty, binary or too large".to_string();
            return Ok(o);
        }

        let texts: Vec<String> = chunks.iter().map(|c| c.text.clone()).collect();
        let embeddings = self.embedder.embed_many(&texts, "document", self.batch_size)?;

        let key = file_key(&path_str);
        let now = now_secs();
        let name = abs_p
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let sig = self.settings_sig();

        if let Ok(mut g) = self.conn.lock() {
            if let Some(conn) = g.as_mut() {
                if let Ok(tx) = conn.transaction() {
                    let _ = tx.execute(
                        "DELETE FROM chunks WHERE collection = ?1 AND path = ?2",
                        params![&self.collection, &path_str],
                    );
                    for (i, (c, emb)) in chunks.iter().zip(embeddings.iter()).enumerate() {
                        let id = format!("{}:{}", key, i);
                        let blob = encode_embedding(emb);
                        let _ = tx.execute(
                            "INSERT OR REPLACE INTO chunks
                             (collection, id, path, name, line, category, source_type, mtime, size, chunk, timestamp, settings, document, embedding)
                             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14)",
                            params![
                                &self.collection,
                                id,
                                &path_str,
                                &name,
                                c.line as i64,
                                category,
                                &c.source_type,
                                mtime,
                                size,
                                i as i64,
                                now,
                                &sig,
                                &c.text,
                                blob,
                            ],
                        );
                    }
                    let _ = tx.commit();
                }
            }
        }

        let mut o = IndexOutcome::new(path_str, "indexed");
        o.chunks = chunks.len();
        Ok(o)
    }

    pub fn delete_file(&self, path: &Path) {
        let p = abs_path(path);
        if let Ok(g) = self.conn.lock() {
            if let Some(conn) = g.as_ref() {
                let _ = conn.execute(
                    "DELETE FROM chunks WHERE collection = ?1 AND path = ?2",
                    params![&self.collection, p],
                );
            }
        }
    }

    pub fn indexed_paths(&self) -> HashSet<String> {
        let mut paths = HashSet::new();
        let Ok(g) = self.conn.lock() else {
            return paths;
        };
        let Some(conn) = g.as_ref() else {
            return paths;
        };
        if let Ok(mut stmt) = conn.prepare(
            "SELECT DISTINCT path FROM chunks WHERE collection = ?1 AND category != 'clipboard'",
        ) {
            if let Ok(rows) = stmt.query_map(params![&self.collection], |row| row.get::<_, String>(0))
            {
                for r in rows.flatten() {
                    if !r.is_empty() {
                        paths.insert(r);
                    }
                }
            }
        }
        paths
    }

    pub fn prune_missing(&self, roots: Option<&[String]>) -> usize {
        let mut removed = 0;
        for path in self.indexed_paths() {
            let outside = match roots {
                Some(rs) => !rs.iter().any(|r| {
                    let r_trim = r.trim_end_matches('/');
                    path == *r || path.starts_with(&format!("{}/", r_trim))
                }),
                None => false,
            };
            if outside || !Path::new(&path).exists() {
                self.delete_file(Path::new(&path));
                removed += 1;
            }
        }
        removed
    }

    // ------------------------------------------------------------------ clipboard
    pub fn upsert_clipboard_entry(
        &self,
        text: &str,
        timestamp: Option<f64>,
        max_chars: usize,
    ) -> Result<Option<String>, EmbeddingError> {
        let trimmed = text.trim();
        if trimmed.is_empty() {
            return Ok(None);
        }
        let clipped: String = trimmed.chars().take(max_chars).collect();
        let ts = timestamp.unwrap_or_else(now_secs);
        let digest = sha1_20(&clipped);
        let entry_id = format!("clip:{}", digest);
        let kind = if parser::looks_like_code(&clipped) {
            "code"
        } else {
            "text"
        };

        let exists = {
            let Ok(g) = self.conn.lock() else {
                return Ok(None);
            };
            if let Some(conn) = g.as_ref() {
                conn.query_row(
                    "SELECT 1 FROM chunks WHERE collection = ?1 AND id = ?2",
                    params![&self.collection, &entry_id],
                    |_| Ok(()),
                )
                .optional()
                .ok()
                .flatten()
                .is_some()
            } else {
                false
            }
        };

        if exists {
            if let Ok(g) = self.conn.lock() {
                if let Some(conn) = g.as_ref() {
                    let _ = conn.execute(
                        "UPDATE chunks SET timestamp = ?1 WHERE collection = ?2 AND id = ?3",
                        params![ts, &self.collection, &entry_id],
                    );
                }
            }
            return Ok(Some(entry_id));
        }

        let embedding = self.embedder.embed(&clipped, "document")?;
        let blob = encode_embedding(&embedding);
        if let Ok(g) = self.conn.lock() {
            if let Some(conn) = g.as_ref() {
                let _ = conn.execute(
                    "INSERT OR REPLACE INTO chunks
                     (collection, id, path, name, line, category, source_type, mtime, size, chunk, timestamp, settings, document, embedding)
                     VALUES (?1, ?2, '', 'clipboard', 1, 'clipboard', ?3, ?4, ?5, 0, ?6, '', ?7, ?8)",
                    params![
                        &self.collection,
                        &entry_id,
                        kind,
                        ts,
                        clipped.len() as i64,
                        ts,
                        &clipped,
                        blob,
                    ],
                );
            }
        }
        Ok(Some(entry_id))
    }

    pub fn clipboard_history(&self, limit: usize) -> Vec<SearchResult> {
        let Ok(g) = self.conn.lock() else {
            return Vec::new();
        };
        let Some(conn) = g.as_ref() else {
            return Vec::new();
        };
        let Ok(mut stmt) = conn.prepare(
            "SELECT id, document, path, line, category, source_type, timestamp, mtime, size, chunk, settings
             FROM chunks
             WHERE collection = ?1 AND category = 'clipboard'
             ORDER BY timestamp DESC
             LIMIT ?2",
        ) else {
            return Vec::new();
        };
        let rows = stmt
            .query_map(params![&self.collection, limit as i64], |row| {
                row_to_search_result(row, None)
            })
            .ok();
        match rows {
            Some(iter) => iter.flatten().collect(),
            None => Vec::new(),
        }
    }

    pub fn trim_clipboard(&self, max_entries: usize) -> usize {
        let Ok(g) = self.conn.lock() else {
            return 0;
        };
        let Some(conn) = g.as_ref() else {
            return 0;
        };
        let mut ids: Vec<String> = Vec::new();
        if let Ok(mut stmt) = conn.prepare(
            "SELECT id FROM chunks WHERE collection = ?1 AND category = 'clipboard' ORDER BY timestamp DESC",
        ) {
            if let Ok(rows) = stmt.query_map(params![&self.collection], |row| row.get::<_, String>(0))
            {
                ids = rows.flatten().collect();
            }
        }
        if ids.len() <= max_entries {
            return 0;
        }
        let stale = &ids[max_entries..];
        let mut removed = 0;
        for id in stale {
            if conn
                .execute(
                    "DELETE FROM chunks WHERE collection = ?1 AND id = ?2",
                    params![&self.collection, id],
                )
                .unwrap_or(0)
                > 0
            {
                removed += 1;
            }
        }
        removed
    }

    pub fn delete_entry(&self, entry_id: &str) {
        if let Ok(g) = self.conn.lock() {
            if let Some(conn) = g.as_ref() {
                let _ = conn.execute(
                    "DELETE FROM chunks WHERE collection = ?1 AND id = ?2",
                    params![&self.collection, entry_id],
                );
            }
        }
    }

    // ------------------------------------------------------------------ search
    pub fn search(
        &self,
        query: &str,
        category_filter: Option<&[&str]>,
        limit: usize,
    ) -> Vec<SearchResult> {
        let query = query.trim();
        if query.is_empty() || self.count() == 0 {
            return Vec::new();
        }
        let vec = match self.embedder.embed(query, "query") {
            Ok(v) => v,
            Err(_) => return self.keyword_search(query, category_filter, limit),
        };

        let cats: Vec<&str> = category_filter
            .unwrap_or(&[])
            .iter()
            .copied()
            .filter(|c| CATEGORIES.contains(c))
            .collect();

        let mut scored: Vec<(f64, SearchResult)> = Vec::new();
        if let Ok(g) = self.conn.lock() {
            if let Some(conn) = g.as_ref() {
                let sql = if cats.is_empty() {
                    "SELECT id, document, path, line, category, source_type, timestamp, mtime, size, chunk, settings, embedding
                     FROM chunks WHERE collection = ?1"
                        .to_string()
                } else {
                    let placeholders: Vec<String> =
                        (0..cats.len()).map(|i| format!("?{}", i + 2)).collect();
                    format!(
                        "SELECT id, document, path, line, category, source_type, timestamp, mtime, size, chunk, settings, embedding
                         FROM chunks WHERE collection = ?1 AND category IN ({})",
                        placeholders.join(",")
                    )
                };

                if let Ok(mut stmt) = conn.prepare(&sql) {
                    let mut bind_vals: Vec<rusqlite::types::Value> =
                        vec![rusqlite::types::Value::Text(self.collection.clone())];
                    for c in &cats {
                        bind_vals.push(rusqlite::types::Value::Text((*c).to_string()));
                    }
                    if let Ok(rows) = stmt.query_map(
                        rusqlite::params_from_iter(bind_vals.iter()),
                        |row| {
                            let blob: Vec<u8> = row.get(11)?;
                            let emb = decode_embedding(&blob);
                            let score = cosine_similarity(&vec, &emb);
                            let sr = row_to_search_result(row, Some(score))?;
                            Ok((score, sr))
                        },
                    ) {
                        for r in rows.flatten() {
                            scored.push(r);
                        }
                    }
                }
            }
        }

        scored.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
        });

        let mut seen = HashSet::new();
        let mut out = Vec::new();
        for (_s, r) in scored {
            let key = if r.path.is_empty() {
                r.id.clone()
            } else {
                r.path.clone()
            };
            if seen.insert(key) {
                out.push(r);
                if out.len() >= limit {
                    break;
                }
            }
        }
        out
    }

    pub fn keyword_search(
        &self,
        query: &str,
        category_filter: Option<&[&str]>,
        limit: usize,
    ) -> Vec<SearchResult> {
        let query = query.trim();
        if query.is_empty() {
            return Vec::new();
        }
        let cats: Vec<&str> = category_filter
            .unwrap_or(&[])
            .iter()
            .copied()
            .filter(|c| CATEGORIES.contains(c))
            .collect();

        let mut rows_out: Vec<SearchResult> = Vec::new();
        if let Ok(g) = self.conn.lock() {
            if let Some(conn) = g.as_ref() {
                let sql = if cats.is_empty() {
                    "SELECT id, document, path, line, category, source_type, timestamp, mtime, size, chunk, settings
                     FROM chunks
                     WHERE collection = ?1 AND instr(lower(document), lower(?2)) > 0
                     ORDER BY timestamp DESC
                     LIMIT ?3"
                        .to_string()
                } else {
                    let placeholders: Vec<String> =
                        (0..cats.len()).map(|i| format!("?{}", i + 4)).collect();
                    format!(
                        "SELECT id, document, path, line, category, source_type, timestamp, mtime, size, chunk, settings
                         FROM chunks
                         WHERE collection = ?1 AND instr(lower(document), lower(?2)) > 0 AND category IN ({})
                         ORDER BY timestamp DESC
                         LIMIT ?3",
                        placeholders.join(",")
                    )
                };

                if let Ok(mut stmt) = conn.prepare(&sql) {
                    let mut bind_vals: Vec<rusqlite::types::Value> = vec![
                        rusqlite::types::Value::Text(self.collection.clone()),
                        rusqlite::types::Value::Text(query.to_string()),
                        rusqlite::types::Value::Integer((limit * 4) as i64),
                    ];
                    for c in &cats {
                        bind_vals.push(rusqlite::types::Value::Text((*c).to_string()));
                    }
                    if let Ok(rows) = stmt.query_map(
                        rusqlite::params_from_iter(bind_vals.iter()),
                        |row| row_to_search_result(row, None),
                    ) {
                        rows_out.extend(rows.flatten());
                    }
                }
            }
        }

        let mut seen = HashSet::new();
        let mut out = Vec::new();
        for r in rows_out {
            let key = if r.path.is_empty() {
                r.id.clone()
            } else {
                r.path.clone()
            };
            if seen.insert(key) {
                out.push(r);
                if out.len() >= limit {
                    break;
                }
            }
        }
        out
    }
}

fn row_to_search_result(
    row: &rusqlite::Row<'_>,
    score: Option<f64>,
) -> rusqlite::Result<SearchResult> {
    let id: String = row.get(0)?;
    let text: String = row.get(1)?;
    let path: String = row.get(2)?;
    let line: i64 = row.get(3)?;
    let category: String = row.get(4)?;
    let source_type: String = row.get(5)?;
    let timestamp: f64 = row.get(6)?;
    let mtime: f64 = row.get(7)?;
    let size: i64 = row.get(8)?;
    let chunk: i64 = row.get(9)?;
    let settings: String = row.get(10)?;

    let mut extra = HashMap::new();
    extra.insert("path".to_string(), json!(path));
    extra.insert("line".to_string(), json!(line));
    extra.insert("category".to_string(), json!(category));
    extra.insert("source_type".to_string(), json!(source_type));
    extra.insert("timestamp".to_string(), json!(timestamp));
    extra.insert("mtime".to_string(), json!(mtime));
    extra.insert("size".to_string(), json!(size));
    extra.insert("chunk".to_string(), json!(chunk));
    extra.insert("settings".to_string(), json!(settings));

    Ok(SearchResult {
        id,
        text,
        path,
        line: line.max(1) as usize,
        category,
        source_type,
        score,
        timestamp,
        extra,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn collection_name_slug() {
        assert_eq!(collection_name("nomic-embed-text"), "aether_nomic-embed-text");
        assert_eq!(collection_name("Foo/Bar:latest"), "aether_foo-bar-latest");
    }

    #[test]
    fn encode_decode_and_cosine() {
        let v1 = vec![1.0f32, 0.0, 0.0];
        let v2 = vec![0.0f32, 1.0, 0.0];
        let decoded = decode_embedding(&encode_embedding(&v1));
        assert_eq!(decoded, v1);
        assert!((cosine_similarity(&v1, &v1) - 1.0).abs() < 1e-6);
        assert!(cosine_similarity(&v1, &v2).abs() < 1e-6);
    }

    #[test]
    fn sqlite_keyword_search_and_delete() {
        let dir = TempDir::new().unwrap();
        let emb = Arc::new(OllamaEmbedder::default());
        let db = AetherDB::new(dir.path(), emb, 800, 100, 1024 * 1024, 1024 * 1024, 32).unwrap();
        assert_eq!(db.count(), 0);

        // Insert a synthetic row directly to test keyword_search & delete without Ollama.
        {
            let g = db.conn.lock().unwrap();
            let conn = g.as_ref().unwrap();
            let blob = encode_embedding(&[1.0, 0.0]);
            conn.execute(
                "INSERT INTO chunks
                 (collection, id, path, name, line, category, source_type, mtime, size, chunk, timestamp, settings, document, embedding)
                 VALUES (?1, 'id1', '/tmp/hello.rs', 'hello.rs', 10, 'code', 'rust', 1.0, 42, 0, 100.0, '800/100', 'fn main() { println!(\"aether\"); }', ?2)",
                params![&db.collection, blob],
            )
            .unwrap();
        }
        assert_eq!(db.count(), 1);
        assert!(db.is_indexed(Path::new("/tmp/hello.rs")));

        let hits = db.keyword_search("aether", Some(&["code"]), 10);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].title(), "hello.rs");
        assert!(hits[0].score.is_none());

        db.delete_file(Path::new("/tmp/hello.rs"));
        assert_eq!(db.count(), 0);
    }
}

