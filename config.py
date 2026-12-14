import os
from dotenv import load_dotenv

load_dotenv()

class Config:
    """Configuration settings for the Causal Memory Core"""
    
    # Database settings
    DB_PATH = os.getenv('DB_PATH', 'causal_memory.db')
    
    # Embedding model settings
    # Default: static model2vec embeddings (no PyTorch, ~150 MB RSS).
    # Any sentence-transformers model still works (e.g. all-MiniLM-L6-v2);
    # changing models triggers an automatic re-embed migration on startup.
    EMBEDDING_MODEL = os.getenv('EMBEDDING_MODEL', 'minishlab/blink-8M')
    EMBEDDING_DIMENSION = 256 if EMBEDDING_MODEL.startswith('minishlab/') else 384
    
    # LLM settings
    OPENAI_API_KEY = os.getenv('OPENAI_API_KEY')
    OPENAI_BASE_URL = os.getenv('OPENAI_BASE_URL')
    LLM_MODEL = os.getenv('LLM_MODEL', 'gpt-4o-mini')
    LLM_TEMPERATURE = float(os.getenv('LLM_TEMPERATURE', '0.1'))
    
    # Search settings
    MAX_POTENTIAL_CAUSES = int(os.getenv('MAX_POTENTIAL_CAUSES', '5'))
    # Query-anchor threshold, calibrated per backend (see cmc_embeddings).
    SIMILARITY_THRESHOLD = float(os.getenv(
        'SIMILARITY_THRESHOLD',
        '0.25' if EMBEDDING_MODEL.startswith('minishlab/') else '0.5'))
    # Cause-candidate floor: deliberately low. Embedding similarity alone is a
    # weak causality signal, so it only shortlists; the judge decides.
    CAUSE_CANDIDATE_THRESHOLD = float(os.getenv('CAUSE_CANDIDATE_THRESHOLD', '0.15'))
    # Heuristic (no judge) soft-link threshold.
    SOFT_LINK_THRESHOLD = float(os.getenv('SOFT_LINK_THRESHOLD', '0.85'))
    TIME_DECAY_HOURS = int(os.getenv('TIME_DECAY_HOURS', '24'))

    # Narrative chain settings
    MAX_CONSEQUENCE_DEPTH = int(os.getenv('MAX_CONSEQUENCE_DEPTH', '2'))

    # Vitality / forgetting
    DECAY_RATE = float(os.getenv('DECAY_RATE', '0.001'))
    ACCESS_BOOST = float(os.getenv('ACCESS_BOOST', '0.2'))
    CAUSAL_BOOST = float(os.getenv('CAUSAL_BOOST', '0.1'))
    MAX_TTL_HOURS = int(os.getenv('MAX_TTL_HOURS', '8760'))
    ARCHIVE_THRESHOLD = float(os.getenv('ARCHIVE_THRESHOLD', '0.05'))
    MAINTENANCE_INTERVAL_HOURS = int(os.getenv('MAINTENANCE_INTERVAL_HOURS', '6'))

    # MCP Server settings
    MCP_SERVER_NAME = os.getenv('MCP_SERVER_NAME', 'causal-memory-core')
    MCP_SERVER_VERSION = os.getenv('MCP_SERVER_VERSION', '1.5.0')

    # Backups (app-level DuckDB snapshots; optional S3-compatible offsite copy)
    BACKUP_DIR = os.getenv('BACKUP_DIR', '')  # default: <db dir>/backups
    BACKUP_INTERVAL_HOURS = float(os.getenv('BACKUP_INTERVAL_HOURS', '24'))
    BACKUP_KEEP = int(os.getenv('BACKUP_KEEP', '7'))
