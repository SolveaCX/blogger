"""Add only the durable translation receipt table; safe to run twice."""
from app import models
from app.db import engine

models.TranslationJob.__table__.create(bind=engine, checkfirst=True)
print('translation_jobs table ready')
