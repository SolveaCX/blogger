from copy import deepcopy

import pytest

from test_api import client, reset_db
from app.routers import translation_jobs as jobs
from app.translation_service import TranslationResult


@pytest.fixture
def context(monkeypatch):
    reset_db()
    user = client.post('/api/auth/register', json=dict(email='jobs@example.com', password='password123', nickname='Jobs')).json()
    auth = {'Authorization': 'Bearer ' + user['access_token']}
    key = client.post('/api/access-keys', json={'name': 'jobs'}, headers=auth).json()['access_key']
    headers = {'X-Access-Key': key}
    site = client.post('/api/sites', json=dict(name='Jobs', slug='jobs', base_url='https://example.com', languages=[{'key': 'en', 'label': 'English'}, {'key': 'es', 'label': 'Español'}]), headers=headers).json()
    base = '/api/sites/' + site['id'] + '/posts'
    posts = {}
    for lang in ['en', 'es']:
        response = client.post(base, json=dict(title=lang+' original', slug='article', language=lang, markdown_content='Original '+lang), headers=headers)
        assert response.status_code == 201, response.text
        p = response.json()
        p = client.post(base+'/'+p['id']+'/publish', headers=headers).json()
        # SQLite persists UTC datetimes without their timezone suffix. Compare
        # durable GET versions on both sides, not an in-memory POST rendering.
        posts[lang] = client.get(base+'/'+p['id'], headers=headers).json()
    source = posts['en']
    article = {key: source[key] for key in ['title', 'slug', 'language', 'html_content', 'markdown_content', 'excerpt', 'cover_image_url', 'meta_title', 'meta_description', 'canonical_url', 'author_display_name', 'category_id']}
    body = dict(article=article, languages=['es'], overwrite_existing=True, request_key='test:original-v1')
    scheduled = []
    monkeypatch.setattr(jobs.executor, 'submit', lambda *args: scheduled.append(args))
    calls = []
    def translate(source):
        calls.append(source.target_language)
        return TranslationResult(title='Título actual', excerpt='Resumen', meta_title='Título SEO', meta_description='Descripción', html_content='<p>Texto traducido</p>')
    monkeypatch.setattr(jobs.posts, 'translate_post', translate)
    return dict(base=base, headers=headers, posts=posts, body=body, scheduled=scheduled, calls=calls)


def prepared(c):
    response = client.post(c['base']+'/translations/jobs', json=c['body'], headers=c['headers'])
    assert response.status_code == 202, response.text
    job = response.json()
    jobs.prepare_job(job['id'])
    response = client.get(c['base']+'/translations/jobs/'+job['id'], headers=c['headers'])
    assert response.status_code == 200, response.text
    return response.json()


def test_prepare_poll_and_replay_do_not_publish_or_regenerate(context):
    c = context
    job = prepared(c)
    assert job['status'] == 'prepared'
    assert c['calls'] == ['es']
    for _ in range(2):
        replay = client.post(c['base']+'/translations/jobs', json=c['body'], headers=c['headers'])
        assert replay.status_code == 202
        assert replay.json()['id'] == job['id']
        jobs.prepare_job(job['id'])
    assert c['calls'] == ['es']
    for lang in ['en', 'es']:
        current = client.get(c['base']+'/'+c['posts'][lang]['id'], headers=c['headers']).json()
        assert current == c['posts'][lang]


def test_publish_keeps_ids_first_dates_and_source_version(context):
    c = context
    job = prepared(c)
    approved = deepcopy(job['generated'])
    approved['es']['html_content'] = '<p>Texto revisado</p>'
    body = dict(expected_request_hash=job['request_hash'], reviewed_translations=approved)
    url = c['base']+'/translations/jobs/'+job['id']+'/publish'
    response = client.post(url, json=body, headers=c['headers'])
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'published'
    before_replay = client.get(c['base']+'/'+c['posts']['es']['id'], headers=c['headers']).json()
    assert before_replay['published_at'] == c['posts']['es']['published_at']
    assert before_replay['markdown_content'] == '<p>Texto revisado</p>'
    assert client.get(c['base']+'/'+c['posts']['en']['id'], headers=c['headers']).json() == c['posts']['en']
    assert client.post(url, json=body, headers=c['headers']).json() == response.json()
    assert client.get(c['base']+'/'+c['posts']['es']['id'], headers=c['headers']).json() == before_replay


@pytest.mark.parametrize('language', ['en', 'es'])
def test_publish_rejects_intervening_source_or_target_edit(context, language):
    c = context
    job = prepared(c)
    response = client.patch(c['base']+'/'+c['posts'][language]['id'], json={'title': 'Concurrent editor'}, headers=c['headers'])
    assert response.status_code == 200, response.text
    response = client.post(c['base']+'/translations/jobs/'+job['id']+'/publish', json={'expected_request_hash': job['request_hash']}, headers=c['headers'])
    assert response.status_code == 409, response.text
    other = 'es' if language == 'en' else 'en'
    assert client.get(c['base']+'/'+c['posts'][other]['id'], headers=c['headers']).json() == c['posts'][other]


def test_request_key_payload_conflict(context):
    c = context
    job = prepared(c)
    conflict = deepcopy(c['body'])
    conflict['overwrite_existing'] = False
    response = client.post(c['base']+'/translations/jobs', json=conflict, headers=c['headers'])
    assert response.status_code == 409
    assert c['calls'] == ['es']


def test_site_url_change_blocks_stale_publication(context):
    c = context
    job = prepared(c)
    site_route = c['base'].removesuffix('/posts')
    assert client.patch(site_route, json={'base_url': 'https://changed.example.com'}, headers=c['headers']).status_code == 200
    response = client.post(c['base']+'/translations/jobs/'+job['id']+'/publish', json={'expected_request_hash': job['request_hash']}, headers=c['headers'])
    assert response.status_code == 409
    assert client.get(c['base']+'/'+c['posts']['es']['id'], headers=c['headers']).json() == c['posts']['es']


def test_review_cannot_silently_drop_a_prepared_language(context):
    c = context
    job = prepared(c)
    response = client.post(c['base']+'/translations/jobs/'+job['id']+'/publish', json={'expected_request_hash': job['request_hash'], 'reviewed_translations': {}}, headers=c['headers'])
    assert response.status_code == 400
    assert client.get(c['base']+'/'+c['posts']['es']['id'], headers=c['headers']).json() == c['posts']['es']


def test_upstream_unknown_does_not_retry(context, monkeypatch):
    c = context
    calls = []
    def fail(*args):
        calls.append(True)
        raise RuntimeError('upstream secret must never escape')
    monkeypatch.setattr(jobs.posts, 'translate_post', fail)
    job = prepared(c)
    assert job['status'] == 'failed_unknown'
    assert 'secret' not in str(job)
    jobs.prepare_job(job['id'])
    assert len(calls) == 1
    assert client.post(c['base']+'/translations/jobs', json=c['body'], headers=c['headers']).json()['id'] == job['id']


def test_existing_synchronous_template_route_preserves_first_publication(context):
    c = context
    body = {key: value for key, value in c['body'].items() if key != 'request_key'}
    response = client.post(c['base']+'/translations/generate-and-publish', json=body, headers=c['headers'])
    assert response.status_code == 200, response.text
    for lang in ['en', 'es']:
        current = client.get(c['base']+'/'+c['posts'][lang]['id'], headers=c['headers']).json()
        assert current['published_at'] == c['posts'][lang]['published_at']
        assert current['id'] == c['posts'][lang]['id']


def test_read_and_publish_require_current_super_admin_access_key(context):
    c = context
    job = prepared(c)
    for method, suffix, body in [('get', '', None), ('post', '/publish', {'expected_request_hash': job['request_hash']})]:
        response = getattr(client, method)(c['base']+'/translations/jobs/'+job['id']+suffix, **({'json': body} if body else {}))
        assert response.status_code == 401
