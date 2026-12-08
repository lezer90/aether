//! Aether - a fast, modern file manager for Linux with built-in content search.

pub mod actions;
pub mod apps;
pub mod archives;
pub mod config;
pub mod database;
pub mod devices;
pub mod embedder;
pub mod fileops;
pub mod git_radar;
pub mod history;
pub mod keybindings;
pub mod parser;
pub mod rice;
pub mod sandbox;
pub mod trash;
pub mod updater;

pub const VERSION: &str = "2.0.0";
pub const APP_NAME: &str = "Aether";
pub const APP_ID: &str = "aether";

/// GitHub repository used for update checks ("owner/name").
/// Change this to your own repository before publishing.
pub const GITHUB_REPO: &str = "your-github-username/aether";
pub const HOMEPAGE: &str = "https://github.com/your-github-username/aether";
