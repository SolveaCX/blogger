"""Prepare -> inspect -> publish translations without a long HTTP request.

The immutable request key is replay safe. A lost running worker is never retried:
upstream costs may be unknown. Publishing is an atomic, version-checked operation.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, schemas
from app.db import SessionLocal, get_db
from app.dependencies import require_super_admin_access_key
from app.routers import posts
from app.translation_service import TranslationResult

router = APIRouter(prefix="/api/sites/{site_id}/posts/translations/jobs", tags=["posts"])
executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="translation-prepare")


class PrepareRequest(schemas.TranslationGenerateFromArticleRequest):
    request_key: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.:-]+$")


class PublishRequest(BaseModel):
    expected_request_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewed_translations: dict[str, TranslationResult] | None = None


def fingerprint(post: models.Post | None) -> str | None:
    if post is None:
        return None
    data = {column.name: str(getattr(post, column.name)) for column in models.Post.__table__.columns}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def site_policy(site: models.Site) -> dict:
    return dict(base_url=site.base_url, languages=site.languages)


def job_response(job: models.TranslationJob) -> dict:
    return dict(id=job.id, request_key=job.request_key, request_hash=job.request_hash,
                status=job.status, generated=job.generated, result=job.result,
                error=job.error, created_at=job.created_at, updated_at=job.updated_at,
                retry_policy="Poll this id; never resubmit an unknown/running generation.")


def owned_job(db: Session, user_id: str, site_id: str, job_id: str) -> models.TranslationJob:
    posts.owned_site_or_404(db, user_id, site_id)
    job = db.get(models.TranslationJob, job_id)
    if job is None or job.site_id != site_id:
        raise HTTPException(404, "Translation job not found")
    return job


def prepare_job(job_id: str) -> None:
    # Atomic claim also makes duplicate executor submissions harmless. No DB
    # transaction, connection, or request-admission permit is held at the provider.
    with SessionLocal() as db:
        claimed = db.execute(update(models.TranslationJob).where(
            models.TranslationJob.id == job_id, models.TranslationJob.status == "queued"
        ).values(status="running"))
        db.commit()
        if claimed.rowcount != 1:
            return
        job = db.get(models.TranslationJob, job_id)
        payload = PrepareRequest.model_validate(job.payload)
        work = [posts.TranslationWorkItem(**item) for item in job.snapshots['work']]
    try:
        translated = posts._translate_work_items(payload.article, work)
        with SessionLocal() as db:
            job = db.get(models.TranslationJob, job_id)
            job.generated = {language: result.model_dump() for language, result in translated.items()}
            job.status = "prepared"
            db.commit()
    except Exception:
        # Do not expose upstream errors containing credentials/content, and do
        # not retry automatically when the upstream charge/completion is unknown.
        with SessionLocal() as db:
            job = db.get(models.TranslationJob, job_id)
            job.status = "failed_unknown"
            job.error = "Generation did not finish with a durable result; reconcile upstream before retrying."
            db.commit()


@router.post("", status_code=202)
def prepare(site_id: str, payload: PrepareRequest,
            user: models.User = Depends(require_super_admin_access_key),
            db: Session = Depends(get_db)) -> dict:
    site = posts.owned_site_or_404(db, user.id, site_id)
    request_hash = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    existing = db.scalar(select(models.TranslationJob).where(
        models.TranslationJob.site_id == site_id,
        models.TranslationJob.request_key == payload.request_key))
    if existing:
        if existing.request_hash != request_hash:
            raise HTTPException(409, "Request key already binds a different payload")
        # Queued means no provider call has started, including after a restart.
        if existing.status == "queued":
            executor.submit(prepare_job, existing.id)
        return job_response(existing)
    article = payload.article
    posts.assert_language_belongs_to_site(site, article.language)
    posts.assert_category_belongs_to_site(db, site_id, article.category_id)
    languages = payload.languages or posts.ordered_language_keys(site)
    for language in languages:
        posts.assert_language_belongs_to_site(site, language)
    options = posts.TranslationOptions([x for x in languages if x != article.language], payload.overwrite_existing)
    if not options.languages:
        raise HTTPException(400, "At least one target language is required")
    work = posts._plan_translation_work(db, site, article, source_post_id=None,
        source_status="draft", options=options, allow_overwrite_published=True)
    source = posts.post_by_language_and_slug(db, site_id, article.language, article.slug)
    if source and posts.template_article_from_post(source) != article:
        raise HTTPException(409, "Source article differs from the current CMS version")
    versions = {language: fingerprint(posts.post_by_language_and_slug(db, site_id, language, article.slug))
                for language in sorted(set([article.language, *options.languages]))}
    job = models.TranslationJob(site_id=site_id, author_id=user.id, request_key=payload.request_key,
        request_hash=request_hash, payload=payload.model_dump(mode='json'),
        snapshots=dict(versions=versions, languages=options.languages,
            site_policy=site_policy(site), work=[asdict(item) for item in work]), status="queued")
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # The winner owns generation; a client can safely poll/replay its key.
        raise HTTPException(409, "Concurrent request key creation; replay the same payload")
    response = job_response(job)
    executor.submit(prepare_job, job.id)
    return response


@router.get("/{job_id}")
def get_job(site_id: str, job_id: str,
            user: models.User = Depends(require_super_admin_access_key),
            db: Session = Depends(get_db)) -> dict:
    return job_response(owned_job(db, user.id, site_id, job_id))


@router.post("/{job_id}/publish")
def publish_job(site_id: str, job_id: str, payload_review: PublishRequest,
                user: models.User = Depends(require_super_admin_access_key),
                db: Session = Depends(get_db)) -> dict:
    try:
        return _publish_job_locked(site_id, job_id, payload_review, user, db)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Concurrent post creation; nothing was published")


def _publish_job_locked(site_id: str, job_id: str, payload_review: PublishRequest,
                        user: models.User, db: Session) -> dict:
    posts.owned_site_or_404(db, user.id, site_id)
    job = db.scalar(select(models.TranslationJob).where(
        models.TranslationJob.id == job_id, models.TranslationJob.site_id == site_id).with_for_update())
    if job is None:
        raise HTTPException(404, "Translation job not found")
    if payload_review.expected_request_hash != job.request_hash:
        raise HTTPException(409, "Prepared request version mismatch")
    if job.status == "published":
        return job_response(job)
    if job.status != "prepared":
        raise HTTPException(409, "Translation job is not prepared")
    payload = PrepareRequest.model_validate(job.payload)
    article = payload.article
    site = posts.owned_site_or_404(db, user.id, site_id)
    if site_policy(site) != job.snapshots['site_policy']:
        raise HTTPException(409, "Site URL or language configuration changed after preparation")
    posts.assert_category_belongs_to_site(db, site_id, article.category_id)
    for language, expected in sorted(job.snapshots['versions'].items()):
        posts.assert_language_belongs_to_site(site, language)
        current = db.scalar(select(models.Post).where(models.Post.site_id == site_id,
            models.Post.language == language, models.Post.slug == article.slug).with_for_update())
        if fingerprint(current) != expected:
            raise HTTPException(409, "Source or target changed after preparation; nothing was published")
    source = posts.post_by_language_and_slug(db, site_id, article.language, article.slug)
    # Existing source is the immutable input, not another article update.
    if source is None:
        source, action = posts.upsert_template_article_post(db, site, article, author_id=job.author_id)
    else:
        action = "skipped"
    approved = job.generated
    if payload_review.reviewed_translations is not None:
        if set(payload_review.reviewed_translations) != set(job.generated):
            raise HTTPException(400, "Reviewed languages must match generated languages exactly")
        approved = {key: value.model_dump() for key, value in payload_review.reviewed_translations.items()}
    results, changed = posts._apply_generated_translations(db, site, article,
        author_id=source.author_id,
        options=posts.TranslationOptions(job.snapshots['languages'], payload.overwrite_existing),
        allow_overwrite_published=True,
        work_items=[posts.TranslationWorkItem(**item) for item in job.snapshots['work']],
        translated_by_language={key: TranslationResult.model_validate(value) for key, value in approved.items()})
    source_result = schemas.TranslationGeneratePublishResult(language=article.language,
        action=action, reason="unchanged_source" if action == "skipped" else None,
        post_id=source.id, status=source.status)
    all_results = [source_result, *results]
    posts.publish_posts(([source] if action != "skipped" else []) + changed, all_results)
    job.result = dict(source_post_id=source.id, source_language=article.language,
        reviewed_sha256=hashlib.sha256(json.dumps(approved, sort_keys=True).encode()).hexdigest(),
        results=[item.model_dump() for item in all_results])
    job.status = "published"
    db.commit()
    return job_response(job)
