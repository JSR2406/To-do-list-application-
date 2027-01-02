"""Synthetic local Flask requests and restart verification; never load user data."""
import os
import tempfile
from pathlib import Path
import subprocess
import sys
import json
import sqlite3
import unittest

# Disposable directory outside ephemeral /tmp for the persistence test.
scratch = tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="synthetic-todo-")
dbfile = Path(scratch.name) / "test.db"
os.environ.update(TODO_LOCAL_ONLY="1", TODO_DB_PATH=str(dbfile),
                  SECRET_KEY="synthetic-local-test-secret-long-12345")
os.environ.pop("VERCEL", None)
from app import app, db, Task, Category, User

class Tests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        scratch.cleanup()

    def setUp(self):
        with app.app_context():
            db.drop_all()
            db.create_all()
        self.a, self.b = app.test_client(), app.test_client()
        self.user(self.a, "fixture_a")
        self.user(self.b, "fixture_b")

    def post(self, c, path, **data):
        with c.session_transaction() as sess:
            token = sess["csrf"]
        return c.post(path, data={"csrf_token":token, **data})

    def user(self, c, username):
        assert c.get("/register").status_code == 200
        assert self.post(c, "/register", username=username, password="long-test-password").status_code == 302
        assert c.get("/login").status_code == 200
        assert self.post(c, "/login", username=username, password="long-test-password").status_code == 302

    def task(self, c, title="test task", **fields):
        assert self.post(c, "/add", title=title, **fields).status_code == 302
        return json.loads(c.get("/export/json").data)[-1]

    def test_owner_crud_csrf_and_templates(self):
        row=self.task(self.a, title="Owner A")
        id=row["id"]
        assert self.a.get("/").status_code == 200
        assert self.a.get(f"/edit/{id}").status_code == 200
        assert self.a.get("/categories").status_code == 200
        assert self.b.get(f"/edit/{id}").status_code == 404
        assert self.post(self.b, f"/edit/{id}", title="not mine").status_code == 404
        assert self.post(self.b, f"/update/{id}/done").status_code == 404
        assert self.post(self.b, f"/delete/{id}").status_code == 404
        assert self.a.get(f"/delete/{id}").status_code == 405
        assert self.a.post(f"/delete/{id}").status_code == 403
        assert self.post(self.a, f"/edit/{id}", title="changed").status_code == 302
        assert self.post(self.a, f"/update/{id}/done").status_code == 302
        updated=json.loads(self.a.get("/export/json").data)[0]
        assert updated["status"] == "done" and updated["completed_at"] is not None and updated["title"] == "changed"
        assert json.loads(self.b.get("/export/json").data) == []
        assert self.post(self.a, f"/delete/{id}").status_code == 302
        assert json.loads(self.a.get("/export/json").data) == []

    def test_invalid_fields_and_category_ownership(self):
        with app.app_context():
            b=User.query.filter_by(username="fixture_b").first()
            category=Category.query.filter_by(user_id=b.id).first().id
        for fields in [{"title":""},{"priority":"bad"},{"due_date":"bad"},{"category_id":str(category)}, {"category_id":"x"}, {"description":"x"*2001}]:
            assert self.post(self.a, "/add", **({"title":"draft"}|fields)).status_code == 400
        assert self.post(self.a, "/categories", name="X", color="bad").status_code == 400
        assert self.post(self.a,f"/category/delete/{category}").status_code == 404
        assert self.a.get("/?category=bad").status_code == 400
        assert json.loads(self.a.get("/export/json").data) == []

    def test_csv_safe_and_no_foreign_legacy_category(self):
        with app.app_context():
            b=User.query.filter_by(username="fixture_b").first()
            foreign=Category.query.filter_by(user_id=b.id).first()
            foreign.name="Private foreign category"
            foreign_id=foreign.id
            a=User.query.filter_by(username="fixture_a").first()
            db.session.add(Task(title="=1+1", user_id=a.id, category_id=foreign_id))
            db.session.commit()
        assert b"Private foreign category" not in self.a.get("/").data
        assert json.loads(self.a.get("/export/json").data)[0]["category"] is None
        assert b"'=1+1" in self.a.get("/export/csv").data
        assert self.post(self.b,f"/category/delete/{foreign_id}").status_code == 409

    def test_bounds_and_storage_restart_backup(self):
        self.task(self.a, title="persistent")
        with app.app_context():
            a=User.query.filter_by(username="fixture_a").first()
            db.session.add_all([Task(title=f"task{i}", user_id=a.id) for i in range(499)])
            db.session.commit()
        assert self.post(self.a, "/add", title="too many").status_code == 409
        assert len(json.loads(self.a.get("/export/json").data)) == 500
        code="from app import app,Task; ctx=app.app_context(); ctx.push(); print(Task.query.count())"
        assert subprocess.check_output([sys.executable,"-c",code], text=True).strip() == "500"
        with sqlite3.connect(dbfile) as src, sqlite3.connect(Path(scratch.name)/"backup.db") as dst:
            src.backup(dst)
            assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert dst.execute("SELECT count(*) FROM task").fetchone()[0] == 500

    def test_literal_search_and_idempotent_completion(self):
        first = self.task(self.a, title="100% complete", tags="literal_tag")
        self.task(self.a, title="Unrelated", tags="literalxtag")
        page = self.a.get("/?search=%25")
        assert page.status_code == 200 and b"100% complete" in page.data and b"Unrelated" not in page.data
        page = self.a.get("/?tag=literal_tag")
        assert page.status_code == 200 and b"100% complete" in page.data and b"Unrelated" not in page.data
        assert self.a.get("/?sort=bad").status_code == 400
        task_id = first["id"]
        assert self.post(self.a, f"/update/{task_id}/done").status_code == 302
        with app.app_context():
            old = db.session.get(Task, task_id).completed_at
        assert old is not None
        assert self.post(self.a, f"/update/{task_id}/done").status_code == 302
        with app.app_context():
            assert db.session.get(Task, task_id).completed_at == old
        assert self.post(self.a, f"/update/{task_id}/working").status_code == 302
        with app.app_context():
            assert db.session.get(Task, task_id).completed_at is None

    def test_fail_closed_and_post_only(self):
        assert self.a.get("/", environ_overrides={"REMOTE_ADDR":"192.0.2.1"}).status_code == 503
        assert self.a.get("/", headers={"Host":"example.invalid"}).status_code == 503
        assert self.a.get("/logout").status_code == 405
        env=os.environ.copy()
        for patch in [{"VERCEL":"1"}, {"SECRET_KEY":"your-secret-key-here-change-in-production"}, {"TODO_LOCAL_ONLY":"0"}]:
            result=subprocess.check_output([sys.executable,"-c","from app import app; print(app.test_client().get('/').status_code)"], env=env|patch, text=True)
            assert result.strip()=="503"

if __name__ == "__main__":
    unittest.main()
