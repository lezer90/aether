//! Multi-format text extraction and line-aware chunking.
//!
//! Every chunk is a `Chunk { text, line, source_type }`:
//! * `line` is the 1-based line where the chunk starts (for PDFs: the page number);
//! * `source_type` is a fine-grained type such as `python`, `markdown` or `pdf`.
//!
//! The coarse search category (`code` / `notes` / `pdf`) comes from `classify`.

use std::collections::HashSet;
use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Chunk {
    pub text: String,
    pub line: usize,
    pub source_type: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParseError(pub String);

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ParseError {}

pub const SKIP_FILENAMES: &[&str] = &[
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "cargo.lock",
    "poetry.lock",
    "composer.lock",
    "gemfile.lock",
    "go.sum",
    "uv.lock",
    "flake.lock",
];

pub const SKIP_SUFFIXES: &[&str] = &[".min.js", ".min.css", ".map", ".bundle.js"];
pub const DEFAULT_IGNORE_DIRS: &[&str] = &[".git", "node_modules", "__pycache__", "venv"];

fn code_ext_map(ext: &str) -> Option<&'static str> {
    match ext {
        ".py" | ".pyi" => Some("python"),
        ".js" | ".mjs" | ".cjs" | ".jsx" => Some("javascript"),
        ".ts" | ".tsx" => Some("typescript"),
        ".rs" => Some("rust"),
        ".go" => Some("go"),
        ".c" | ".h" => Some("c"),
        ".cc" | ".cpp" | ".cxx" | ".hpp" | ".hh" => Some("cpp"),
        ".java" => Some("java"),
        ".kt" | ".kts" => Some("kotlin"),
        ".swift" => Some("swift"),
        ".rb" => Some("ruby"),
        ".php" => Some("php"),
        ".cs" => Some("csharp"),
        ".scala" => Some("scala"),
        ".lua" => Some("lua"),
        ".zig" => Some("zig"),
        ".nim" => Some("nim"),
        ".dart" => Some("dart"),
        ".ex" | ".exs" => Some("elixir"),
        ".erl" => Some("erlang"),
        ".hs" => Some("haskell"),
        ".ml" => Some("ocaml"),
        ".clj" => Some("clojure"),
        ".sh" | ".bash" | ".zsh" | ".fish" => Some("shell"),
        ".ps1" => Some("powershell"),
        ".sql" => Some("sql"),
        ".r" => Some("r"),
        ".jl" => Some("julia"),
        ".html" | ".htm" => Some("html"),
        ".css" => Some("css"),
        ".scss" => Some("scss"),
        ".sass" => Some("sass"),
        ".vue" => Some("vue"),
        ".svelte" => Some("svelte"),
        ".json" => Some("json"),
        ".yaml" | ".yml" => Some("yaml"),
        ".toml" => Some("toml"),
        ".ini" | ".cfg" => Some("ini"),
        ".conf" => Some("conf"),
        ".xml" => Some("xml"),
        ".gradle" => Some("gradle"),
        ".cmake" => Some("cmake"),
        ".nix" => Some("nix"),
        ".tf" => Some("terraform"),
        ".proto" => Some("protobuf"),
        ".graphql" => Some("graphql"),
        ".vim" => Some("vim"),
        ".el" => Some("elisp"),
        ".dockerfile" => Some("docker"),
        _ => None,
    }
}

fn code_filename_map(name: &str) -> Option<&'static str> {
    match name {
        "makefile" | "justfile" => Some("make"),
        "dockerfile" | "containerfile" => Some("docker"),
        "pkgbuild" | ".bashrc" | ".zshrc" | ".profile" => Some("shell"),
        "cmakelists.txt" => Some("cmake"),
        "rakefile" | "gemfile" => Some("ruby"),
        _ => None,
    }
}

fn note_ext_map(ext: &str) -> Option<&'static str> {
    match ext {
        ".md" | ".markdown" | ".mdx" => Some("markdown"),
        ".txt" => Some("text"),
        ".rst" => Some("rst"),
        ".org" => Some("org"),
        ".adoc" => Some("asciidoc"),
        ".tex" => Some("latex"),
        _ => None,
    }
}

pub fn source_type(path: &Path) -> Option<&'static str> {
    let name = path.file_name()?.to_string_lossy().to_lowercase();
    if let Some(t) = code_filename_map(&name) {
        return Some(t);
    }
    let ext = path
        .extension()
        .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
        .unwrap_or_default();
    code_ext_map(&ext)
        .or_else(|| note_ext_map(&ext))
        .or_else(|| (ext == ".pdf").then_some("pdf"))
}

pub fn classify(path: &Path) -> Option<&'static str> {
    let name = path.file_name()?.to_string_lossy().to_lowercase();
    if SKIP_FILENAMES.contains(&name.as_str())
        || SKIP_SUFFIXES.iter().any(|s| name.ends_with(s))
    {
        return None;
    }
    if code_filename_map(&name).is_some() {
        return Some("code");
    }
    let ext = path
        .extension()
        .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
        .unwrap_or_default();
    if ext == ".pdf" {
        return Some("pdf");
    }
    if note_ext_map(&ext).is_some() {
        return Some("notes");
    }
    if code_ext_map(&ext).is_some() {
        return Some("code");
    }
    None
}

pub fn is_ignored_path(path: &Path, ignore_dirs: &HashSet<String>, include_hidden: bool) -> bool {
    let Some(parent) = path.parent() else {
        return false;
    };
    for comp in parent.components() {
        if let std::path::Component::Normal(os) = comp {
            let part = os.to_string_lossy();
            if ignore_dirs.contains(part.as_ref()) {
                return true;
            }
            if !include_hidden && part.starts_with('.') {
                return true;
            }
        }
    }
    false
}

/// Collect indexable files below `root`, pruning ignored directories. Never follows symlinked dirs.
pub fn iter_files(root: &Path, ignore_dirs: &HashSet<String>, include_hidden: bool) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        let mut subdirs = Vec::new();
        let mut files = Vec::new();
        for entry in entries.flatten() {
            let p = entry.path();
            let Ok(meta) = fs::symlink_metadata(&p) else {
                continue;
            };
            if meta.file_type().is_symlink() {
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            if meta.is_dir() {
                if !ignore_dirs.contains(&name) && (include_hidden || !name.starts_with('.')) {
                    subdirs.push(p);
                }
            } else if classify(&p).is_some() {
                files.push(p);
            }
        }
        files.sort();
        out.extend(files);
        subdirs.sort();
        for d in subdirs.into_iter().rev() {
            stack.push(d);
        }
    }
    out
}

pub fn looks_binary(data: &[u8]) -> bool {
    if data.is_empty() {
        return false;
    }
    let head = &data[..data.len().min(8192)];
    if head.contains(&0) {
        return true;
    }
    match std::str::from_utf8(head) {
        Ok(_) => false,
        Err(e) => e.valid_up_to() < head.len().saturating_sub(4),
    }
}

pub fn read_text(path: &Path, max_bytes: usize) -> Result<Option<String>, ParseError> {
    let meta = fs::metadata(path).map_err(|e| ParseError(format!("{}: {}", path.display(), e)))?;
    let size = meta.len() as usize;
    if size == 0 || size > max_bytes {
        return Ok(None);
    }
    let data = fs::read(path).map_err(|e| ParseError(format!("{}: {}", path.display(), e)))?;
    if looks_binary(&data) {
        return Ok(None);
    }
    let mut text = String::from_utf8_lossy(&data).into_owned();
    if let Some(stripped) = text.strip_prefix('\u{FEFF}') {
        text = stripped.to_string();
    }
    if text.trim().is_empty() {
        return Ok(None);
    }
    Ok(Some(text.replace("\r\n", "\n").replace('\r', "\n")))
}

pub fn chunk_lines(
    lines: &[&str],
    first_line: usize,
    chunk_size: usize,
    overlap: usize,
    kind: &str,
) -> Vec<Chunk> {
    let mut items: Vec<(usize, String)> = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let lineno = first_line + i;
        if line.len() <= chunk_size {
            items.push((lineno, (*line).to_string()));
        } else {
            let step = (chunk_size.saturating_sub(overlap)).max(1);
            let chars: Vec<char> = line.chars().collect();
            let mut start = 0;
            while start < chars.len() {
                let end = (start + chunk_size).min(chars.len());
                items.push((lineno, chars[start..end].iter().collect()));
                start += step;
            }
        }
    }

    let mut chunks = Vec::new();
    let mut buf: Vec<(usize, String)> = Vec::new();
    let mut size = 0usize;
    let mut fresh = false;

    let flush = |buf: &[(usize, String)], chunks: &mut Vec<Chunk>| {
        let mut start = 0;
        while start < buf.len() && buf[start].1.trim().is_empty() {
            start += 1;
        }
        let body = &buf[start..];
        let joined: String = body
            .iter()
            .map(|(_, t)| t.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        let text = joined.trim_end().to_string();
        if !text.trim().is_empty() {
            chunks.push(Chunk {
                text,
                line: body[0].0,
                source_type: kind.to_string(),
            });
        }
    };

    let mut i = 0;
    while i < items.len() {
        let (lineno, ref text) = items[i];
        let add = text.len() + 1;
        if fresh && size + add > chunk_size {
            flush(&buf, &mut chunks);
            let mut carry: Vec<(usize, String)> = Vec::new();
            let mut carried = 0usize;
            for item in buf.iter().rev() {
                if carried + item.1.len() + 1 > overlap {
                    break;
                }
                carry.insert(0, item.clone());
                carried += item.1.len() + 1;
            }
            buf = carry;
            size = carried;
            fresh = false;
            continue;
        }
        buf.push((lineno, text.clone()));
        size += add;
        fresh = true;
        i += 1;
    }
    if fresh {
        flush(&buf, &mut chunks);
    }
    chunks
}

fn heading_level(line: &str) -> Option<usize> {
    let hashes = line.bytes().take_while(|&b| b == b'#').count();
    if (1..=6).contains(&hashes) {
        let rest = &line[hashes..];
        if rest.starts_with(char::is_whitespace) && !rest.trim().is_empty() {
            return Some(hashes);
        }
    }
    None
}

pub fn chunk_markdown(
    text: &str,
    chunk_size: usize,
    overlap: usize,
    kind: &str,
) -> Vec<Chunk> {
    let mut offset = 0usize;
    let mut body = text;
    if let Some(after_start) = text.strip_prefix("---\n") {
        if let Some(end_idx) = after_start.find("\n---\n") {
            let fm_end = 4 + end_idx + 5;
            offset = text[..fm_end].matches('\n').count();
            body = &text[fm_end..];
        }
    }

    let lines: Vec<&str> = body.split('\n').collect();
    let mut sections: Vec<(usize, Vec<String>, Vec<&str>)> = Vec::new();
    let mut trail: Vec<(usize, String)> = Vec::new();
    let mut current: Vec<&str> = Vec::new();
    let mut start = 0usize;
    let mut in_fence = false;

    for (idx, &line) in lines.iter().enumerate() {
        let trimmed = line.trim_start();
        if trimmed.starts_with("```") || trimmed.starts_with("~~~") {
            in_fence = !in_fence;
        }
        let hm = if in_fence { None } else { heading_level(line) };
        if let Some(level) = hm {
            if current.iter().any(|s| !s.trim().is_empty()) {
                sections.push((
                    start,
                    trail.iter().map(|(_, t)| t.clone()).collect(),
                    current,
                ));
            }
            trail.retain(|(l, _)| *l < level);
            trail.push((level, line.trim().to_string()));
            current = vec![line];
            start = idx;
        } else {
            current.push(line);
        }
    }
    if current.iter().any(|s| !s.trim().is_empty()) {
        sections.push((
            start,
            trail.iter().map(|(_, t)| t.clone()).collect(),
            current,
        ));
    }

    let mut chunks = Vec::new();
    for (start_idx, heads, sec_lines) in sections {
        let context = if heads.len() > 1 {
            heads[..heads.len() - 1]
                .iter()
                .map(|h| h.trim_start_matches('#').trim())
                .collect::<Vec<_>>()
                .join(" > ")
        } else {
            String::new()
        };
        for mut ch in chunk_lines(&sec_lines, start_idx + 1 + offset, chunk_size, overlap, kind) {
            if !context.is_empty() {
                ch.text = format!("[{}]\n{}", context, ch.text);
            }
            chunks.push(ch);
        }
    }
    chunks
}

pub fn parse_pdf(
    path: &Path,
    chunk_size: usize,
    overlap: usize,
    max_bytes: usize,
) -> Result<Vec<Chunk>, ParseError> {
    let meta = fs::metadata(path).map_err(|e| ParseError(format!("{}: {}", path.display(), e)))?;
    if meta.len() as usize > max_bytes {
        return Ok(Vec::new());
    }
    // Use pdftotext (poppler) for PDF extraction
    let out = Command::new("pdftotext")
        .args(["-enc", "UTF-8", &path.to_string_lossy(), "-"])
        .output()
        .map_err(|_| ParseError("pdftotext is not installed".into()))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
        return Err(ParseError(format!(
            "{}: unreadable PDF ({})",
            path.file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default(),
            err
        )));
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let mut chunks = Vec::new();
    for (idx, page_raw) in text.split('\x0C').enumerate() {
        let page_no = idx + 1;
        let cleaned = page_raw.trim();
        if cleaned.is_empty() {
            continue;
        }
        let page_lines: Vec<&str> = cleaned.split('\n').collect();
        for mut ch in chunk_lines(&page_lines, 1, chunk_size, overlap, "pdf") {
            ch.line = page_no;
            chunks.push(ch);
        }
    }
    Ok(chunks)
}

pub fn parse_file(
    path: &Path,
    chunk_size: usize,
    overlap: usize,
    max_bytes: usize,
    max_pdf_bytes: usize,
) -> Result<Vec<Chunk>, ParseError> {
    let Some(category) = classify(path) else {
        return Ok(Vec::new());
    };
    let kind = source_type(path).unwrap_or("text");
    if category == "pdf" {
        return parse_pdf(path, chunk_size, overlap, max_pdf_bytes);
    }
    let Some(text) = read_text(path, max_bytes)? else {
        return Ok(Vec::new());
    };
    if kind == "markdown" {
        return Ok(chunk_markdown(&text, chunk_size, overlap, kind));
    }
    let lines: Vec<&str> = text.split('\n').collect();
    Ok(chunk_lines(&lines, 1, chunk_size, overlap, kind))
}

pub fn chunk_plain_text(
    text: &str,
    chunk_size: usize,
    overlap: usize,
    kind: &str,
) -> Vec<Chunk> {
    let cleaned = text.replace("\r\n", "\n");
    let trimmed = cleaned.trim_matches('\n');
    if trimmed.trim().is_empty() {
        return Vec::new();
    }
    let lines: Vec<&str> = trimmed.split('\n').collect();
    chunk_lines(&lines, 1, chunk_size, overlap, kind)
}

pub fn looks_like_code(text: &str) -> bool {
    let lines: Vec<&str> = text
        .split('\n')
        .filter(|ln| !ln.trim().is_empty())
        .take(40)
        .collect();
    if lines.is_empty() {
        return false;
    }
    let kw_prefixes = [
        "def ", "class ", "fn ", "func ", "function ", "import ", "from ", "#include", "let ",
        "const ", "var ", "pub ", "return ", "if ", "for ", "while ",
    ];
    let hits = lines
        .iter()
        .filter(|ln| {
            let t = ln.trim();
            t.ends_with('{')
                || t.ends_with('}')
                || t.ends_with(';')
                || kw_prefixes.iter().any(|k| t.starts_with(k))
                || ln.contains("=>")
                || ln.contains("::")
                || ln.contains("->")
                || ln.contains("$(")
                || ln.contains("&&")
                || ln.contains("||")
        })
        .count();
    (hits as f64 / lines.len() as f64) >= 0.3
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_classify_and_chunk_markdown() {
        assert_eq!(classify(Path::new("main.rs")), Some("code"));
        assert_eq!(classify(Path::new("README.md")), Some("notes"));
        assert_eq!(classify(Path::new("doc.pdf")), Some("pdf"));
        assert_eq!(classify(Path::new("Cargo.lock")), None);

        let md = "# Top\n\n## Sub\nHello world\n";
        let chunks = chunk_markdown(md, 800, 100, "markdown");
        assert_eq!(chunks.len(), 2);
        assert!(chunks[1].text.starts_with("[Top]"));
    }

    #[test]
    fn test_looks_like_code() {
        assert!(looks_like_code("fn main() {\n    let x = 1;\n}\n"));
        assert!(!looks_like_code("Just a normal sentence.\nAnother line of prose."));
    }
}
