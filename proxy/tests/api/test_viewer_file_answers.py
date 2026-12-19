"""What the dashboard's viewer is answered for a PDF and a picture, by the real
app's own routes: the workspace file, the chat's media and a shared chat's
copy (a version of the document pane is ``tests/media/test_document_downloads``).
Each answer says who may keep it (``test_cache_rule.py`` has the rule), names
the one file it is of, and a range asked by another file's validator is
answered with the whole file, never with a part of this one.

Run: cd proxy && venv/bin/pytest tests/api/test_viewer_file_answers.py -v
"""

from __future__ import annotations

import json
import uuid

import pytest

from storage import database as task_store
from tests.api import test_cache_rule_kinds as kinds
from tests.api.test_cache_rule import ASK_FIRST, KEEP_NOTHING

tree = kinds.tree

FILES = {
    "plan.pdf": ("application/pdf", b"%PDF-1.7\n" + bytes(range(200)) + b"\n%%EOF\n"),
    "photo.png": ("image/png", kinds.PNG + bytes(range(200))),
}


def _shared_copy(tree, name: str, mime: str) -> str:
    """The address of a file in a shared chat's copy."""
    chat_id, token = str(uuid.uuid4()), f"tok-{uuid.uuid4().hex}"
    task_store.upsert_user("viewer-other", "v@test.com", "Other", "member")
    task_store.create_chat(chat_id, kinds.OWNER, kinds.AGENT)
    task_store.create_media_token(token, str(tree / "workspace" / name), mime=mime, media_kind="file",
                                  chat_id=chat_id, agent=kinds.AGENT, owner_sub=kinds.OWNER)
    task_store.add_chat_message(chat_id, "event", event_type="file", event_data=json.dumps(
        {"filename": name, "download_url": f"/v1/media/{token}?download=1"}))
    made = kinds.client.post("/v1/shares", json={"target_kind": "chat", "target_id": chat_id,
                                                 "grantee": "viewer-other"})
    assert made.status_code == 200, made.text
    return f"/v1/shares/{made.json()['share']['id']}/media/{token}"


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("road", ["workspace", "media", "shared copy"])
def test_the_file_is_one_file_and_its_reader_alone_keeps_it(tree, road, name):
    mime, body = FILES[name]
    (tree / "workspace" / name).write_bytes(body)
    path = {
        "workspace": lambda: f"/v1/agents/{kinds.AGENT}/files/workspace/{name}?download=true",
        "media": lambda: f"/v1/media/{kinds._token(tree, f'workspace/{name}', mime, 'file')}?download=1",
        "shared copy": lambda: _shared_copy(tree, name, mime),
    }[road]()
    whole = kinds._get(path, 200, ASK_FIRST)
    assert whole.content == body
    # The first byte names the file: its size, and a validator in the strong form.
    first = kinds._get(path, 206, ASK_FIRST, headers={"range": "bytes=0-0"})
    assert first.headers["content-range"] == f"bytes 0-0/{len(body)}"
    tag = first.headers["etag"]
    assert tag == whole.headers["etag"] and tag.startswith('"')
    part = kinds._get(path, 206, ASK_FIRST, headers={"range": "bytes=10-19", "if-range": tag})
    assert part.content == body[10:20] and part.headers["etag"] == tag
    assert part.headers["content-range"] == f"bytes 10-19/{len(body)}"
    # A reader that holds the whole file asks first.
    assert kinds._get(path, 304, ASK_FIRST, headers={"if-none-match": tag}).content == b""
    # A range is never answered "you have it", and never with a part of another file.
    kinds._get(path, 206, ASK_FIRST, headers={"range": "bytes=10-19", "if-none-match": tag})
    other = kinds._get(path, 200, ASK_FIRST, headers={"range": "bytes=10-19", "if-range": '"another"'})
    assert other.content == body
    kinds._get(path, 416, KEEP_NOTHING, headers={"range": f"bytes={len(body)}-"})
    kinds._as(None)
    kinds._get(path, 401, KEEP_NOTHING, headers={"range": "bytes=0-0"})


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("road", ["workspace", "media"])
def test_a_file_that_changed_is_another_file(tree, road, name):
    mime, body = FILES[name]
    file = tree / "workspace" / name
    file.write_bytes(body)
    path = (f"/v1/agents/{kinds.AGENT}/files/workspace/{name}?download=true" if road == "workspace"
            else f"/v1/media/{kinds._token(tree, f'workspace/{name}', mime, 'file')}?download=1")
    tag = kinds._get(path, 206, ASK_FIRST, headers={"range": "bytes=0-0"}).headers["etag"]
    # Replaced by one of the same size, as an agent's write does it.
    new = tree / "workspace" / "new"
    new.write_bytes(body[:-1] + b"!")
    new.replace(file)
    answer = kinds._get(path, 200, ASK_FIRST, headers={"range": "bytes=10-19", "if-range": tag})
    assert answer.content == body[:-1] + b"!" and answer.headers["etag"] != tag
    assert kinds._get(path, 200, ASK_FIRST, headers={"if-none-match": tag}).content == body[:-1] + b"!"
