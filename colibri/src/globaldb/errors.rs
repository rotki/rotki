use thiserror::Error;

#[derive(Debug, Error)]
pub enum DBError {
    #[error("DB QUERY ERROR DUE TO {0}")]
    Sql(#[from] rusqlite::Error),
    #[error("Global database worker failed: {0}")]
    Worker(#[from] tokio::task::JoinError),
}

pub type DBOutput<T> = std::result::Result<T, DBError>;
