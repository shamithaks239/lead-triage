from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base
from app.config import settings
# Some hosts give "postgres://", but SQLAlchemy needs "postgresql://"
db_url = settings.database_url
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
# SQLite needs this flag because FastAPI uses multiple threads
connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}

engine = create_engine(db_url, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

def get_db():
    """Gives each web request its own DB session, then closes it."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()