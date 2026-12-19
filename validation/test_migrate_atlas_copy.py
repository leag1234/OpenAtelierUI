# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Gaël Duval
import json
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import migrate_atlas_copy as coordinator
from test_migrate_sqlite import add_chat_file_link, add_group_import_schema, insert_flat_group, build_source, build_template
from test_openatelierui_instance import DockerDouble, IMAGE
from validation import openatelierui_instance as instance


def add_notes(source):
    db = sqlite3.connect(source)
    db.executescript(
        "CREATE TABLE note(id TEXT NOT NULL PRIMARY KEY,user_id TEXT,title TEXT,data JSON,meta JSON,created_at BIGINT,updated_at BIGINT);"
        "CREATE TABLE pinned_note(id TEXT NOT NULL PRIMARY KEY,user_id TEXT NOT NULL,note_id TEXT NOT NULL,created_at BIGINT NOT NULL);"
        "ALTER TABLE access_grant RENAME TO old_access_grant;"
        "CREATE TABLE access_grant(id TEXT NOT NULL PRIMARY KEY,resource_type TEXT NOT NULL,resource_id TEXT NOT NULL,principal_type TEXT NOT NULL,principal_id TEXT NOT NULL,permission TEXT NOT NULL,created_at BIGINT NOT NULL);"
        "DROP TABLE old_access_grant;"
    )
    db.execute("INSERT INTO note VALUES(?,?,?,?,?,?,?)", (
        "note-one", "u1", "Workshop plan", '{"content":{"md":"Bring the maps."}}', None, 1700000000, 1700000001
    ))
    db.execute("INSERT INTO note VALUES(?,?,?,?,?,?,?)", (
        "note-two", "u1", "Private reminder", None, "null", 1700000002, 1700000003
    ))
    db.execute("INSERT INTO pinned_note VALUES('pin-one','u1','note-two',1700000004)")
    db.commit()
    db.close()


def add_chat_copy(db, chat_id):
    source = db.execute('SELECT * FROM "chat" WHERE id="c1"').fetchone()
    columns = [row[1] for row in db.execute('PRAGMA table_info("chat")')]
    values = dict(zip(columns, source))
    values.update(id=chat_id, title=f"Synthetic {chat_id}")
    db.execute(
        f'INSERT INTO "chat" ({",".join(columns)}) VALUES ({",".join("?" for _ in columns)})',
        [values[column] for column in columns],
    )
    message_columns = [row[1] for row in db.execute('PRAGMA table_info("chat_message")')]
    for source_message in db.execute('SELECT * FROM "chat_message" WHERE chat_id="c1" ORDER BY id').fetchall():
        message = dict(zip(message_columns, source_message))
        node_id = message["id"].removeprefix("c1-")
        message.update(id=f"{chat_id}-{node_id}", chat_id=chat_id)
        db.execute(
            f'INSERT INTO "chat_message" ({",".join(message_columns)}) VALUES ({",".join("?" for _ in message_columns)})',
            [message[column] for column in message_columns],
        )


def expand_realistic_copy(source, uploads):
    """Expand the minimal fixture to the size and domains reported by Atlas."""
    db = sqlite3.connect(source)
    db.execute('ALTER TABLE "user" ADD COLUMN timezone TEXT')
    for index in range(2, 11):
        user_id = f"u{index}"
        email = f"u{index}@example.invalid"
        db.execute("INSERT INTO auth VALUES (?,?,?,?,?,?)", (user_id, email, "bcrypt-placeholder", 1, None, None))
        db.execute(
            "INSERT INTO user VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, f"Synthetic User {index}", email, "user", "", "t", "t", "t", "{}", "{}", None, None, "{}", "{}", "{}", None),
        )
        timezone = (
            sqlite3.Binary(b"legacy-not-text") if index == 2
            else "bad\x00zone" if index == 3
            else f"Etc/GMT+{index - 1}"
        )
        settings = '[]' if index == 2 else '{"theme":"x","theme":"y"}' if index == 3 else "{}"
        db.execute('UPDATE "user" SET timezone=?,settings=? WHERE id=?', (timezone, settings, user_id))
    for index in range(2, 127):
        chat_id = f"c{index}"
        owner = f"u{((index - 1) % 10) + 1}"
        question_id, answer_id = f"q{index}", f"a{index}"
        messages = {
            question_id: {"id": question_id, "parentId": None, "childrenIds": [answer_id], "role": "user", "content": f"Question {index}"},
            answer_id: {"id": answer_id, "parentId": question_id, "childrenIds": [], "role": "assistant", "content": f"Answer {index}"},
        }
        payload = {
            "messages": (
                [{"legacy_preview": True}]
                if index in {2, 3, 4}
                else [messages[question_id], messages[answer_id]]
            ),
            "history": {"messages": messages, "currentId": answer_id},
        }
        if index == 17:
            payload["history"]["messages"][answer_id]["usage"] = {
                "prompt_tokens": 999,
                "completion_tokens": 2,
            }
        db.execute(
            "INSERT INTO chat VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (chat_id, owner, f"Synthetic chat {index}", "t", "t", None, 0, json.dumps(payload), 0, "{}", None, "{}", "{}", None, answer_id, "{}", None),
        )
        for node_id, node in messages.items():
            db.execute(
                "INSERT INTO chat_message VALUES (?,?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL)",
                (f"{chat_id}-{node_id}", chat_id, owner, node["role"], node["parentId"], json.dumps(node["content"])),
            )
            if node["role"] == "assistant":
                db.execute(
                    "UPDATE chat_message SET output=?,status_history=?,usage=?,files=?,error=? WHERE id=?",
                    (
                        json.dumps({"tool": "synthetic", "result": index}),
                        json.dumps([{"action": "tool", "done": True}]),
                        json.dumps({"prompt_tokens": index, "completion_tokens": 2}),
                        json.dumps([]),
                        json.dumps({"message": "synthetic prior error"}) if index % 17 == 0 else None,
                        f"{chat_id}-{node_id}",
                    ),
                )
    for index in range(2, 47):
        file_id = f"f{index}"
        owner = f"u{((index - 1) % 10) + 1}"
        filename = f"synthetic-{index}.txt"
        blob = f"synthetic fixture {index}\n".encode()
        (uploads / f"{file_id}_{filename}").write_bytes(blob)
        meta = json.dumps({"file_hash": hashlib.sha256(blob).hexdigest(), "size": len(blob)})
        db.execute(
            "INSERT INTO file VALUES (?,?,?,?,?,NULL,?,?,?)",
            (file_id, owner, filename, meta, "t", "{}", "t", f"/app/data/uploads/{file_id}_{filename}"),
        )
    db.execute("CREATE TABLE chat_file(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,chat_id TEXT NOT NULL,file_id TEXT NOT NULL,message_id TEXT,created_at BIGINT NOT NULL,updated_at BIGINT NOT NULL)")
    for index in range(1, 2):
        chat_id, file_id = f"c{index}", f"f{index}"
        owner = "u1" if index == 1 else f"u{((index - 1) % 10) + 1}"
        message_id = "q" if index == 1 else f"q{index}"
        db.execute("INSERT INTO chat_file VALUES (?,?,?,?,?,?,?)", (f"link{index}", owner, chat_id, file_id, message_id, 10, 11))
        row = db.execute("SELECT chat FROM chat WHERE id=?", (chat_id,)).fetchone()
        payload = json.loads(row[0])
        filename = "synthetic.html" if index == 1 else f"synthetic-{index}.txt"
        payload["history"]["messages"][message_id]["files"] = [{
            "type": "file", "id": file_id, "url": file_id, "name": filename,
            "status": "uploaded", "file": {"id": file_id, "user_id": owner, "filename": filename},
        }]
        db.execute("UPDATE chat SET chat=? WHERE id=?", (json.dumps(payload), chat_id))
    db.executescript(
        'DROP TABLE IF EXISTS folder; CREATE TABLE folder(id TEXT PRIMARY KEY,parent_id TEXT,user_id TEXT,name TEXT,items JSON,meta JSON,is_expanded BOOLEAN,created_at BIGINT,updated_at BIGINT);'
        'INSERT INTO folder VALUES("folder-one",NULL,"u1","Synthetic root","[]","{}",1,10,11);'
        'INSERT INTO folder VALUES("folder-two","folder-one","u1","Synthetic child","[]","{}",0,12,13);'
        'DROP TABLE IF EXISTS shared_chat; CREATE TABLE shared_chat(id TEXT); INSERT INTO shared_chat VALUES("share-one");'
        'DROP TABLE IF EXISTS feedback; CREATE TABLE feedback(id TEXT); INSERT INTO feedback VALUES("feedback-one");'
        'DROP TABLE IF EXISTS api_key; CREATE TABLE api_key(id TEXT); INSERT INTO api_key VALUES("secret-record-not-activated");'
        'DROP TABLE IF EXISTS calendar; CREATE TABLE calendar(id TEXT); INSERT INTO calendar VALUES("calendar-one");'
        'DROP TABLE IF EXISTS "group"; CREATE TABLE "group"(id TEXT); INSERT INTO "group" VALUES("unsupported-group");'
        'DROP TABLE IF EXISTS group_member; CREATE TABLE group_member(id TEXT);'
    )
    db.execute("INSERT INTO access_grant VALUES ('round7-grant','tool','tool-private','user','u1','read',12)")
    db.execute("UPDATE chat SET folder_id='folder-one' WHERE id='c1'")
    db.execute("UPDATE chat SET folder_id='folder-two' WHERE id='c11'")
    first = json.loads(db.execute("SELECT chat FROM chat WHERE id='c1'").fetchone()[0])
    first["messages"] = [first["history"]["messages"][node_id] for node_id in ("q", "b")]
    db.execute("UPDATE chat SET chat=? WHERE id='c1'", (json.dumps(first),))
    db.execute(
        "UPDATE chat_message SET usage=? WHERE id='c17-a17'",
        (json.dumps({"prompt_tokens": 999, "completion_tokens": 2}),),
    )
    db.commit()
    db.close()


class AtlasCopyCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source, self.uploads, self.template = self.root / "source.db", self.root / "uploads", self.root / "template.db"
        build_source(self.source, self.uploads)
        build_template(self.template)
        add_notes(self.source)

    def _run(self, mode, label, target=None, **options):
        return coordinator.run(mode, self.source, self.uploads, self.template,
                               self.root / (label + "-workspace"),
                               self.root / (label + "-target") if mode == "convert" else target, **options)

    def _add_nonfatal_blocker(self):
        db = sqlite3.connect(self.source)
        db.execute("UPDATE auth SET session_stamp='retained-session' WHERE id='u1'")
        db.commit(); db.close()

    def _note_rows(self, path):
        db = sqlite3.connect(path)
        try:
            return db.execute(
                "SELECT id,user_id,title,data,meta,created_at,updated_at,is_pinned "
                "FROM openatelier_private_note ORDER BY id"
            ).fetchall()
        finally:
            db.close()

    def test_preview_keeps_full_snapshot_and_never_publishes_target(self):
        source_before = self.source.read_bytes()
        upload_before = (self.uploads / "f1_synthetic.html").read_bytes()
        template_before = self.template.read_bytes()
        result = self._run("preview", "preview")
        workspace = self.root / "preview-workspace"
        self.assertTrue(result["ok"])
        self.assertFalse(result["target_created"])
        self.assertEqual((result["note_count"], result["pinned_note_count"]), (2, 1))
        self.assertEqual((workspace / "source.sqlite").read_bytes(), source_before)
        self.assertEqual((workspace / "uploads" / "f1_synthetic.html").read_bytes(), upload_before)
        stage = sqlite3.connect(workspace / "core-staging.sqlite")
        self.assertEqual(stage.execute("SELECT COUNT(*) FROM note").fetchone()[0], 0)
        self.assertEqual(stage.execute("SELECT COUNT(*) FROM pinned_note").fetchone()[0], 0)
        stage.close()
        self.assertFalse((self.root / "preview-target").exists())
        self.assertEqual((self.root / "preview-workspace").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.source.read_bytes(), (self.uploads / "f1_synthetic.html").read_bytes(), self.template.read_bytes()),
                         (source_before, upload_before, template_before))

    def test_convert_accepts_referenced_upload_above_old_sixteen_mib_bound(self):
        payload = b"A" * (17 * 1024 * 1024)
        upload = self.uploads / "f1_synthetic.html"
        upload.write_bytes(payload)
        db = sqlite3.connect(self.source)
        db.execute(
            "UPDATE file SET meta=? WHERE id='f1'",
            (json.dumps({"file_hash": hashlib.sha256(payload).hexdigest(), "size": len(payload)}),),
        )
        db.commit()
        db.close()

        result = self._run("convert", "above-old-limit")

        self.assertTrue(result["ok"], result)
        self.assertTrue(result["target_created"])
        self.assertGreater(result["input_bytes"], 16 * 1024 * 1024)
        self.assertEqual(result["upload_bytes"], len(payload))
        self.assertEqual(result["upload_limit_bytes"], coordinator.core.MAX_UPLOAD_BYTES)
        self.assertEqual(hashlib.sha256(upload.read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())

    def test_existing_archived_foreign_key_violation_allows_only_explicit_partial_copy(self):
        with sqlite3.connect(self.source) as db:
            db.execute('CREATE UNIQUE INDEX chat_pk_fixture ON chat(id)')
            db.execute('CREATE TABLE shared_chat(id TEXT PRIMARY KEY,chat_id TEXT REFERENCES chat(id) ON DELETE CASCADE)')
            db.execute("INSERT INTO shared_chat VALUES('retained-share','deleted-chat')")
            original_violations = db.execute('PRAGMA foreign_key_check').fetchall()
        original = self.source.read_bytes()
        preview = self._run('preview', 'dangling-preview')
        self.assertTrue(preview['ok'], preview)
        refused = self._run('convert', 'dangling-refuse')
        self.assertEqual(refused['reason'], 'partial_copy_requires_explicit_opt_in')
        self.assertFalse((self.root / 'dangling-refuse-target').exists())
        result = self._run('convert', 'dangling-copy', allow_partial_copy=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'converted_partial_copy_only')
        self.assertFalse(result['cutover'])
        workspace = self.root / 'dangling-copy-workspace'
        report = json.loads((workspace / 'core-convert.json').read_text())
        self.assertIn({'code': 'source_foreign_key_archived_only', 'count': 1, 'fatal': False,
                       'detail': 'Dangling relationship retained only in the exact source archive.',
                       'diagnostic': {'table': 'shared_chat', 'parent': 'chat', 'constraint': '0'}}, report['blockers'])
        archive = Path(report['archive']['path']) / 'source.sqlite'
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(self.source.read_bytes(), original)
        with sqlite3.connect(workspace / 'core-staging.sqlite') as stage:
            self.assertEqual(stage.execute('PRAGMA foreign_key_check').fetchall(), original_violations)
        target = self.root / 'dangling-copy-target' / 'webui.db'
        with sqlite3.connect(target) as db:
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(db.execute('SELECT id FROM chat').fetchall(), [('c1',)])
        self.assertEqual(len(self._note_rows(target)), 2)

    def test_existing_active_foreign_key_violation_is_fatal(self):
        with sqlite3.connect(self.source) as db:
            db.execute('CREATE UNIQUE INDEX user_pk_fixture ON user(id)')
            db.execute('ALTER TABLE chat RENAME TO chat_original')
            columns = db.execute('PRAGMA table_info(chat_original)').fetchall()
            declarations = ','.join('"' + row[1] + '" ' + row[2] for row in columns)
            db.execute(f'CREATE TABLE chat({declarations}, FOREIGN KEY(user_id) REFERENCES user(id))')
            db.execute('INSERT INTO chat SELECT * FROM chat_original')
            db.execute('DROP TABLE chat_original')
            db.execute("UPDATE chat SET user_id='deleted-user'")
        before = self.source.read_bytes()
        result = self._run('convert', 'active-dangling', allow_partial_copy=True)
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['reason'], 'fatal_core_input')
        report = json.loads((self.root / 'active-dangling-workspace' / 'core-preview.json').read_text())
        self.assertTrue(any(item['code'] == 'source_foreign_key_invalid' and item['fatal'] for item in report['blockers']))
        self.assertFalse((self.root / 'active-dangling-target').exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_existing_dangling_chat_file_excludes_affected_chat(self):
        with sqlite3.connect(self.source) as db:
            add_chat_copy(db, 'c2')
            db.execute('CREATE UNIQUE INDEX chat_pk_fixture ON chat(id)')
            db.execute('CREATE UNIQUE INDEX file_pk_fixture ON file(id)')
            db.execute('CREATE TABLE chat_file(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,chat_id TEXT NOT NULL REFERENCES chat(id),file_id TEXT NOT NULL REFERENCES file(id),message_id TEXT,created_at BIGINT NOT NULL,updated_at BIGINT NOT NULL)')
            db.execute("INSERT INTO chat_file VALUES('bad-link','u1','c1','deleted-file','q',10,11)")
        before = self.source.read_bytes()
        result = self._run('convert', 'dangling-link', allow_partial_copy=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['excluded_chats'], [{'chat_id': 'c1', 'code': 'private_chat_file_reference_invalid_or_ambiguous', 'count': 1}])
        report = json.loads((self.root / 'dangling-link-workspace' / 'core-convert.json').read_text())
        self.assertTrue(any(item['code'] == 'source_foreign_key_archived_only' and item['diagnostic']['table'] == 'chat_file' for item in report['blockers']))
        with sqlite3.connect(self.root / 'dangling-link-target' / 'webui.db') as db:
            self.assertEqual(db.execute('SELECT id FROM chat').fetchall(), [('c2',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual((Path(report['archive']['path']) / 'source.sqlite').read_bytes(), before)
        self.assertEqual(self.source.read_bytes(), before)

    def test_current_lineage_group_and_reserved_metadata_partial_copy(self):
        add_group_import_schema(self.source, self.template)
        insert_flat_group(self.source)
        with sqlite3.connect(self.source) as db:
            db.execute('UPDATE alembic_version SET version_num=?', (coordinator.core.V0133_ALEMBIC_HEAD,))
            add_chat_copy(db, "c2")
            db.execute('UPDATE chat SET meta=? WHERE id=?', ('{"_mdk_private_saved_work":{"version":1,"last_read_at":7}}', 'c2'))
            db.execute('UPDATE "group" SET meta=?,permissions=?', ('null', '{"features":{"api_keys":true}}'))
        for allowed in (True, False):
            label = str(allowed).lower()
            with sqlite3.connect(self.source) as db:
                db.execute('UPDATE "group" SET meta=?,permissions=?', ('null' if allowed else None, json.dumps({'features':{'api_keys':allowed}})))
            before = self.source.read_bytes()
            report = self._run('preview', 'group-preview-'+label)
            self.assertTrue(report['ok'], report)
            self.assertEqual(report['excluded_chats'], [{'chat_id':'c2','code':'private_chat_metadata_reserved_key_collision','count':1,'metadata_key':'_mdk_private_saved_work'}])
            refused = self._run('convert', 'group-refuse-'+label)
            self.assertEqual(refused['reason'], 'partial_copy_requires_explicit_opt_in')
            result = self._run('convert', 'group-convert-'+label, allow_partial_copy=True)
            self.assertTrue(result['ok'], result)
            target = self.root / ('group-convert-'+label+'-target')
            with sqlite3.connect(target/'webui.db') as db:
                self.assertEqual(db.execute('SELECT id FROM chat').fetchall(), [('c1',)])
                permissions, members, meta = db.execute('SELECT permissions,user_ids,meta FROM "group"').fetchone()
                self.assertEqual(json.loads(permissions), {'features':{'api_keys':allowed}})
                self.assertEqual(json.loads(members), ['u1'])
                self.assertIsNone(meta)
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            receipt = json.loads((self.root/('group-convert-'+label+'-workspace')/'core-convert.json').read_text())
            self.assertEqual(receipt['group_import']['api_key_permission_groups'], 1)
            self.assertEqual((Path(receipt['archive']['path'])/'source.sqlite').read_bytes(), before)
            self.assertEqual(self.source.read_bytes(), before)
        for i, malformed in enumerate(('{"features":{"api_keys":1}}','{"features":{"api_keys":true,"api_keys":false}}','{"features":{"api_keys":true,"other":true}}')):
            with sqlite3.connect(self.source) as db:
                db.execute('UPDATE "group" SET permissions=?', (malformed,))
            self.assertFalse(self._run('preview', f'group-invalid-{i}')['ok'])

    def test_current_lineage_recovers_only_coherent_selected_continuation(self):
        with sqlite3.connect(self.source) as db:
            db.execute('UPDATE alembic_version SET version_num=?', (coordinator.core.V0133_ALEMBIC_HEAD,))
            for chat_id, pointer in (("lagged-a", "b"), ("lagged-b", None), ("conflict", "b"), ("foreign", "b"), ("attachment", "b")):
                add_chat_copy(db, chat_id)
                payload = json.loads(db.execute('SELECT chat FROM chat WHERE id=?', (chat_id,)).fetchone()[0])
                nodes = payload['history']['messages']
                nodes['b']['childrenIds'] = ['next-q']
                nodes['next-q'] = {'id':'next-q','parentId':'b','childrenIds':['next-a'],'role':'user','content':'Continue'}
                nodes['next-a'] = {'id':'next-a','parentId':'next-q','childrenIds':[],'role':'assistant','content':'Continuation'}
                payload['history']['currentId'] = 'next-a'
                payload['messages'] = [nodes[x] for x in ('q','b','next-q','next-a')]
                if chat_id == 'conflict':
                    db.execute('UPDATE chat_message SET content=? WHERE id=?', (json.dumps('Different answer'), chat_id+'-b'))
                if chat_id == 'foreign':
                    nodes['next-q']['user_id'] = 'foreign-owner'
                if chat_id == 'attachment':
                    nodes['next-q']['files'] = [{'id':'unknown'}]
                db.execute('UPDATE chat SET chat=?,current_message_id=? WHERE id=?', (json.dumps(payload), pointer, chat_id))
        before = self.source.read_bytes()
        report = self._run('preview','lagged-preview')
        self.assertTrue(report['ok'], report)
        self.assertEqual({x['chat_id'] for x in report['recovered_chat_graphs']}, {'lagged-a','lagged-b'})
        self.assertEqual({x['chat_id'] for x in report['excluded_chats']}, {'conflict','foreign','attachment'})
        result = self._run('convert','lagged-convert',allow_partial_copy=True)
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['recovered_chat_graphs'],report['recovered_chat_graphs'])
        with sqlite3.connect(self.root/'lagged-convert-target/webui.db') as d:
            for chat_id in ('lagged-a','lagged-b'):
                payload=json.loads(d.execute('SELECT chat FROM chat WHERE id=?',(chat_id,)).fetchone()[0])
                self.assertEqual(payload['history']['currentId'],'next-a')
                self.assertEqual(len(payload['history']['messages']),5)
                self.assertEqual(payload['history']['messages']['next-a']['content'],'Continuation')
                self.assertEqual(payload['history']['messages']['next-q']['user_id'],'u1')
            self.assertEqual(d.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertEqual(self.source.read_bytes(),before)

    def test_conversion_resource_refusal_names_measured_budget(self):
        before = self.source.read_bytes()
        limit = coordinator.core.PROVISIONAL_CONVERSION_PEAK_RSS_BYTES
        with patch.object(coordinator.core, "_resource_bytes", return_value=limit + 1):
            report = self._run("convert", "rss-budget", allow_partial_copy=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "resource_budget_exceeded")
        self.assertEqual(report["exceeded_resource_budgets"], [
            {"budget": "process_peak_rss_bytes", "measured": limit + 1, "limit": limit},
        ])
        self.assertEqual(report["metrics"]["provisional_peak_rss_limit_bytes"], limit)
        self.assertFalse(report["target_created"])
        self.assertFalse(report["cutover_eligible"])
        self.assertFalse((self.root / "rss-budget-target").exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_current_lineage_archives_valid_file_links_to_absent_chats(self):
        add_chat_file_link(self.source)
        with sqlite3.connect(self.source) as db:
            db.execute('UPDATE alembic_version SET version_num=?', (coordinator.core.V0133_ALEMBIC_HEAD,))
            db.execute('ALTER TABLE user ADD COLUMN timezone TEXT')
            db.execute("UPDATE user SET settings='null'")
            db.execute('CREATE UNIQUE INDEX chat_pk_fixture ON chat(id)')
            db.execute('CREATE UNIQUE INDEX file_pk_fixture ON file(id)')
            db.execute('ALTER TABLE chat_file RENAME TO previous_chat_file')
            db.execute('CREATE TABLE chat_file(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,chat_id TEXT NOT NULL REFERENCES chat(id),file_id TEXT NOT NULL REFERENCES file(id),message_id TEXT,created_at BIGINT NOT NULL,updated_at BIGINT NOT NULL)')
            db.execute('INSERT INTO chat_file SELECT * FROM previous_chat_file')
            db.execute('DROP TABLE previous_chat_file')
            for i in range(2):
                db.execute('INSERT INTO chat_file VALUES(?,?,?,?,?,?,?)', (f'orphan-{i}', 'u1', f'absent-{i}', 'f1', 'missing' if i == 0 else None, 10, 11))
            self.assertEqual(len(db.execute('PRAGMA foreign_key_check').fetchall()), 2)
        before = self.source.read_bytes()
        report = self._run('preview', 'orphan-preview', recover_missing_attachments=True)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['archived_orphan_chat_file_link_count'], 2)
        self.assertEqual(report['excluded_chats'], [])
        result = self._run('convert', 'orphan-convert', allow_partial_copy=True, recover_missing_attachments=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['archived_orphan_chat_file_links'], report['archived_orphan_chat_file_links'])
        receipt = json.loads((self.root/'orphan-convert-workspace/core-convert.json').read_text())
        self.assertEqual(receipt['user_settings']['reset_to_defaults_count'], 0)
        self.assertEqual(receipt['user_settings']['empty_settings_normalized_count'], 1)
        self.assertTrue(receipt['user_settings']['target_readback_exact'])
        with sqlite3.connect(self.root/'orphan-convert-target/webui.db') as db:
            self.assertEqual(db.execute('SELECT id FROM chat').fetchall(), [('c1',)])
            self.assertEqual(db.execute('SELECT id FROM file').fetchall(), [('f1',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual((Path(receipt['archive']['path'])/'source.sqlite').read_bytes(), before)
        self.assertEqual(self.source.read_bytes(), before)
        with sqlite3.connect(self.source) as db:
            db.execute("UPDATE chat_file SET user_id='foreign' WHERE id='orphan-0'")
        rejected = self._run('preview', 'foreign-orphan', recover_missing_attachments=True)
        self.assertFalse(rejected['ok'])

    def test_explicit_missing_attachment_recovery_preserves_graph_and_valid_files(self):
        with sqlite3.connect(self.source) as db:
            add_chat_copy(db, "c2")
        add_chat_file_link(self.source)
        with sqlite3.connect(self.source) as db:
            db.execute('CREATE UNIQUE INDEX chat_pk_fixture ON chat(id)')
            db.execute('CREATE UNIQUE INDEX file_pk_fixture ON file(id)')
            db.execute('ALTER TABLE chat_file RENAME TO previous_chat_file')
            db.execute('CREATE TABLE chat_file(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,chat_id TEXT NOT NULL REFERENCES chat(id),file_id TEXT NOT NULL REFERENCES file(id),message_id TEXT,created_at BIGINT NOT NULL,updated_at BIGINT NOT NULL)')
            db.execute('INSERT INTO chat_file SELECT * FROM previous_chat_file')
            db.execute('DROP TABLE previous_chat_file')
            db.execute("INSERT INTO chat_file VALUES('missing-link','u1','c1','deleted-file','q',10,11)")
            payload = json.loads(db.execute("SELECT chat FROM chat WHERE id='c1'").fetchone()[0])
            graph = payload['history']['messages']
            missing = {'type': 'file', 'id': 'deleted-file', 'name': 'deleted.txt', 'url': 'deleted-file',
                       'file': {'id': 'deleted-file', 'user_id': 'u1', 'filename': 'deleted.txt',
                                'path': '/app/data/uploads/deleted-file_deleted.txt'}}
            graph['q']['files'].append(missing)
            payload['files'] = graph['q']['files']
            payload['messages'] = [graph['q'], graph['b']]
            db.execute("UPDATE chat SET chat=? WHERE id='c1'", (json.dumps(payload),))
            db.execute("UPDATE chat_message SET files=? WHERE id='c1-q'", (json.dumps(graph['q']['files']),))
        before = self.source.read_bytes()
        previews = self._run('preview', 'recovery-preview', recover_missing_attachments=True)
        self.assertTrue(previews['ok'], previews)
        self.assertEqual(previews['omitted_attachment_count'], 1)
        self.assertEqual(previews['excluded_chat_count'], 0)
        with self.assertRaises(coordinator.Refusal) as refused:
            self._run('convert', 'missing-opt-in', recover_missing_attachments=True)
        self.assertEqual(refused.exception.code, 'attachment_recovery_requires_partial_copy')
        result = self._run('convert', 'recovery', allow_partial_copy=True, recover_missing_attachments=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['status'], 'converted_partial_copy_only')
        self.assertEqual(result['omitted_attachments'], previews['omitted_attachments'])
        target = self.root / 'recovery-target'
        with sqlite3.connect(target / 'webui.db') as db:
            self.assertEqual(db.execute('SELECT id FROM chat ORDER BY id').fetchall(), [('c1',), ('c2',)])
            recovered, meta = map(json.loads, db.execute("SELECT chat,meta FROM chat WHERE id='c1'").fetchone())
            self.assertEqual(recovered['history']['currentId'], 'b')
            self.assertEqual(set(recovered['history']['messages']), {'q', 'a', 'b'})
            self.assertEqual(recovered['history']['messages']['q']['childrenIds'], ['a', 'b'])
            self.assertEqual(recovered['history']['messages']['a']['content'], 'Answer A')
            self.assertEqual(recovered['history']['messages']['b']['content'], 'Answer B')
            self.assertEqual(recovered['history']['messages']['q']['content'], 'Question')
            for files in (recovered['files'], recovered['history']['messages']['q']['files'], recovered['messages'][0]['files']):
                self.assertEqual([item['id'] for item in files], ['f1'])
            self.assertEqual(meta['_oa_missing_attachments'], {'version': 1, 'filenames': ['deleted.txt']})
            self.assertEqual(db.execute('SELECT id FROM file').fetchall(), [('f1',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        core_report = json.loads((self.root / 'recovery-workspace' / 'core-convert.json').read_text())
        self.assertEqual((Path(core_report['archive']['path']) / 'source.sqlite').read_bytes(), before)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual((target / 'uploads' / 'f1_synthetic.html').read_bytes(), (self.uploads / 'f1_synthetic.html').read_bytes())

    def test_recovery_refuses_ambiguous_missing_attachment_representations(self):
        for case in ('foreign-owner', 'mismatched-id', 'missing-descriptor', 'orphan-upload', 'flat-conflict', 'normalized-conflict'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source, uploads, template = root/'source.db', root/'uploads', root/'template.db'
                build_source(source, uploads)
                build_template(template)
                add_chat_file_link(source, file_id='absent', descriptor=case != 'missing-descriptor')
                with sqlite3.connect(source) as db:
                    payload = json.loads(db.execute("SELECT chat FROM chat WHERE id='c1'").fetchone()[0])
                    if case != 'missing-descriptor':
                        descriptor = payload['history']['messages']['q']['files'][0]
                        descriptor['file']['path'] = '/app/data/uploads/absent_synthetic.html'
                        if case == 'foreign-owner':
                            descriptor['file']['user_id'] = 'another-owner'
                        if case == 'mismatched-id':
                            descriptor['file']['id'] = 'f1'
                        if case == 'orphan-upload':
                            (uploads/'absent_synthetic.html').write_bytes(b'present')
                        if case in {'flat-conflict', 'normalized-conflict'}:
                            conflict = json.loads(json.dumps(descriptor))
                            conflict['file']['user_id'] = 'another-owner'
                            if case == 'flat-conflict':
                                payload['messages'] = [{'id': 'q', 'role': 'user', 'content': 'Question', 'files': [conflict]}]
                            else:
                                db.execute("UPDATE chat_message SET files=? WHERE id='c1-q'", (json.dumps([conflict]),))
                        db.execute("UPDATE chat SET chat=? WHERE id='c1'", (json.dumps(payload),))
                report = coordinator.core.preview(source, uploads, template, include_private_chat_metadata=True,
                                                  archive_unsupported_domains=True, recover_missing_attachments=True)
                self.assertEqual(report.get('omitted_attachments', []), [], report)
                self.assertIn('c1', {entry['chat_id'] for entry in report['excluded_chats']})

    def test_explicit_partial_copy_quarantines_only_chat_local_anomalies(self):
        db = sqlite3.connect(self.source)
        for chat_id in ("c2", "c3", "c4"):
            add_chat_copy(db, chat_id)
        db.execute('UPDATE "chat" SET current_message_id="a" WHERE id="c1"')
        db.execute('DELETE FROM "chat_message" WHERE id="c2-b"')
        db.execute(
            'CREATE TABLE chat_file(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,chat_id TEXT NOT NULL,file_id TEXT NOT NULL,message_id TEXT,created_at BIGINT NOT NULL,updated_at BIGINT NOT NULL)'
        )
        db.execute(
            'INSERT INTO chat_file VALUES ("link-c3","u1","c3","f1","q",10,11)'
        )
        db.commit()
        db.close()
        source_before = self.source.read_bytes()

        result = self._run(
            "convert",
            "quarantined-chats",
            allow_partial_copy=True,
        )

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "converted_partial_copy_only")
        self.assertEqual(result["excluded_chat_count"], 3)
        self.assertEqual(
            {(item["chat_id"], item["code"]) for item in result["excluded_chats"]},
            {
                ("c1", "chat_selected_branch_mismatch"),
                ("c2", "chat_message_set_mismatch"),
                ("c3", "private_chat_file_reference_invalid_or_ambiguous"),
            },
        )
        target = self.root / "quarantined-chats-target" / "webui.db"
        target_db = sqlite3.connect(target)
        try:
            self.assertEqual(
                target_db.execute('SELECT id FROM "chat" ORDER BY id').fetchall(),
                [("c4",)],
            )
            self.assertEqual(target_db.execute('PRAGMA integrity_check').fetchone(), ("ok",))
        finally:
            target_db.close()
        self.assertEqual(self.source.read_bytes(), source_before)
        core_report = json.loads(
            (self.root / "quarantined-chats-workspace" / "core-convert.json").read_text()
        )
        self.assertFalse(core_report["fatal"])
        self.assertEqual(core_report["imported_counts"]["chat"], 1)
        self.assertTrue(Path(core_report["archive"]["path"], "source.sqlite").is_file())

    def test_convert_merges_exact_note_values_and_pins_after_core_import(self):
        source_before, template_before = self.source.read_bytes(), self.template.read_bytes()
        upload_before = (self.uploads / "f1_synthetic.html").read_bytes()
        result = self._run("convert", "convert")
        target = self.root / "convert-target"
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["cutover"] is False)
        self.assertTrue(result["originals_unchanged"])
        self.assertEqual(self._note_rows(target / "webui.db"), [
            ("note-one", "u1", "Workshop plan", '{"content":{"md":"Bring the maps."}}', None, 1700000000, 1700000001, 0),
            ("note-two", "u1", "Private reminder", None, "null", 1700000002, 1700000003, 1),
        ])
        self.assertTrue(list(self.root.glob("convert-target.source-archive-*/source.sqlite")))
        archive = next(self.root.glob("convert-target.source-archive-*/source.sqlite"))
        self.assertEqual(archive.read_bytes(), source_before)
        core_report = json.loads((self.root / "convert-workspace" / "core-convert.json").read_text())
        self.assertTrue(core_report["archive"]["exact_full_source_copy"])
        self.assertEqual(core_report["archive"]["source_sqlite_sha256"], hashlib.sha256(source_before).hexdigest())
        self.assertEqual((self.root / "convert-workspace" / "source.sqlite").read_bytes(), source_before)
        self.assertEqual((self.source.read_bytes(), (self.uploads / "f1_synthetic.html").read_bytes(), self.template.read_bytes()),
                         (source_before, upload_before, template_before))

    def test_large_coordinated_source_with_notes_uses_fresh_transaction(self):
        with sqlite3.connect(self.source) as db:
            # Grow only the freelist, leaving the known source schema and valid records intact.
            db.execute('CREATE TABLE padding(value BLOB)')
            db.execute('INSERT INTO padding VALUES(zeroblob(?))', (9*1024*1024,))
            db.execute('DROP TABLE padding')
        self.assertGreater(self.source.stat().st_size, coordinator.notes.MAX_DB)
        before = self.source.read_bytes()
        preview = self._run('preview', 'large-notes-preview')
        self.assertTrue(preview['ok'], preview)
        result = self._run('convert', 'large-notes-convert')
        self.assertTrue(result['ok'], result)
        target = self.root/'large-notes-convert-target'
        self.assertEqual(len(self._note_rows(target/'webui.db')), 2)
        self.assertEqual(self.source.read_bytes(), before)
        receipt = json.loads((self.root/'large-notes-convert-workspace/private-notes-convert.json').read_text())
        self.assertEqual(receipt['target_transaction'], 'core_conversion')
        self.assertTrue(receipt['readback_exact'])
        with sqlite3.connect(target/'webui.db') as d:
            self.assertEqual(d.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_failed_notes_insertion_keeps_final_target_absent(self):
        before = self.source.read_bytes()
        with patch.object(coordinator.notes, 'insert_validated_notes', side_effect=coordinator.notes.Refusal('resource_limit', exceeded_resource_budgets=[{'budget':'note_count','measured':257,'limit':256}])):
            result = self._run('convert', 'failed-notes')
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'resource_limit')
        self.assertEqual(result['exceeded_resource_budgets'], [{'budget':'note_count','measured':257,'limit':256}])
        self.assertFalse((self.root/'failed-notes-target').exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_note_grant_refuses_before_core_stage_trim(self):
        db = sqlite3.connect(self.source)
        db.execute("INSERT INTO access_grant VALUES('grant-note','note','note-one','user','u1','read',1700000005)")
        db.commit()
        db.close()
        source_before = self.source.read_bytes()
        result = self._run("preview", "refused")
        workspace = self.root / "refused-workspace"
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "note_grants_unsupported")
        self.assertFalse((workspace / "core-staging.sqlite").exists())
        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertFalse((self.root / "refused-target").exists())

    def test_foreign_pin_refuses_before_core_stage_trim(self):
        db = sqlite3.connect(self.source)
        db.execute("UPDATE pinned_note SET user_id='other'")
        db.commit()
        db.close()
        source_before = self.source.read_bytes()
        result = self._run("preview", "foreign-pin")
        workspace = self.root / "foreign-pin-workspace"
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "orphan_pin")
        self.assertFalse((workspace / "core-staging.sqlite").exists())
        self.assertEqual(self.source.read_bytes(), source_before)


    def test_trigger_refuses_before_stage_trim(self):
        db = sqlite3.connect(self.source)
        db.execute("CREATE TRIGGER note_delete_mutates_user AFTER DELETE ON note BEGIN UPDATE user SET name='changed' WHERE id='u1'; END")
        db.commit(); db.close()
        original = self.source.read_bytes()
        result = self._run("preview", "trigger")
        workspace = self.root / "trigger-workspace"
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "source_views_or_triggers_unsupported")
        self.assertFalse((workspace / "core-staging.sqlite").exists())
        self.assertEqual(self.source.read_bytes(), original)
        db = sqlite3.connect(workspace / "source.sqlite")
        self.assertEqual(db.execute("SELECT name FROM user WHERE id='u1'").fetchone()[0], "Synthetic User")
        db.close()

    def test_disjoint_paths_reject_duplicates_and_output_input_alias(self):
        path = self.root / "same"
        for outputs, inputs in (([path, path], []), ([path], [path])):
            with self.subTest(outputs=outputs, inputs=inputs), self.assertRaises(coordinator.Refusal):
                coordinator._disjoint(outputs, inputs)


    def test_partial_preview_stays_inspectable_but_conversion_refuses_by_default(self):
        self._add_nonfatal_blocker()
        before = self.source.read_bytes()
        preview = self._run("preview", "partial-preview")
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["status"], "preview_partial")
        self.assertGreater(preview["core_blocker_count"], 0)
        refused = self._run("convert", "partial-default")
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["reason"], "partial_copy_requires_explicit_opt_in")
        self.assertFalse((self.root / "partial-default-target").exists())
        self.assertTrue((self.root / "partial-default-workspace" / "core-preview.json").exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_explicit_partial_copy_optin_keeps_archive_and_blocker_status(self):
        self._add_nonfatal_blocker()
        before = self.source.read_bytes()
        result = self._run("convert", "partial-optin", allow_partial_copy=True)
        target = self.root / "partial-optin-target"
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "converted_partial_copy_only")
        self.assertTrue(result["partial_copy_opt_in"])
        self.assertIs(result["cutover"], False)
        self.assertTrue(result["originals_unchanged"])
        archive = next(self.root.glob("partial-optin-target.source-archive-*/source.sqlite"))
        archived = sqlite3.connect(archive)
        self.assertEqual(archived.execute("SELECT session_stamp FROM auth WHERE id='u1'").fetchone()[0], "retained-session")
        archived.close()
        self.assertEqual(len(self._note_rows(target / "webui.db")), 2)
        self.assertEqual(self.source.read_bytes(), before)

    def test_realistic_auxiliary_domains_are_archived_without_blocking_core_copy(self):
        expand_realistic_copy(self.source, self.uploads)
        before = self.source.read_bytes()
        preview = self._run("preview", "realistic-aux")
        self.assertTrue(preview["ok"], preview)
        core_preview = json.loads((self.root / "realistic-aux-workspace" / "core-preview.json").read_text())
        codes = {item["code"] for item in core_preview["blockers"]}
        for code in (
            "unsupported_nonempty_domain_shared_chat",
            "unsupported_nonempty_domain_feedback", "unsupported_nonempty_domain_api_key",
            "unsupported_nonempty_domain_calendar", "source_schema_mismatch_group",
        ):
            self.assertIn(code, codes)
        self.assertEqual(core_preview["user_timezones"]["preserved_count"], 7)
        self.assertEqual(core_preview["user_timezones"]["reset_to_existing_or_default_count"], 2)
        self.assertEqual(len(core_preview["blockers"]), 14)
        self.assertEqual(
            sum(item["code"] == "chat_preview_rebuilt_from_selected_graph"
                for item in core_preview["blockers"]),
            3,
        )
        self.assertEqual(
            sum(item["code"] == "invalid_user_timezone" for item in core_preview["blockers"]),
            2,
        )
        self.assertEqual(
            sum(item["code"] == "invalid_user_settings_reset" for item in core_preview["blockers"]),
            2,
        )
        self.assertNotIn(
            "unsupported_user_field_timezone",
            {item["code"] for item in core_preview["blockers"]},
        )
        self.assertFalse(core_preview["fatal"])
        self.assertEqual(preview["core_fatal_blocker_count"], 0)
        result = self._run("convert", "realistic-aux-convert", allow_partial_copy=True)
        self.assertTrue(result["ok"], result)
        converted_report = json.loads(
            (self.root / "realistic-aux-convert-workspace" / "core-convert.json").read_text()
        )
        self.assertTrue(converted_report["user_settings"]["target_readback_exact"])
        target = sqlite3.connect(self.root / "realistic-aux-convert-target" / "webui.db")
        self.assertEqual(target.execute("SELECT COUNT(*) FROM user").fetchone()[0], 10)
        self.assertEqual(target.execute("SELECT COUNT(*) FROM chat").fetchone()[0], 126)
        self.assertEqual(target.execute("SELECT COUNT(*) FROM file").fetchone()[0], 46)
        self.assertEqual(target.execute("SELECT folder_id,share_id FROM chat WHERE id='c1'").fetchone(), ("folder-one", None))
        self.assertEqual(target.execute("SELECT folder_id,share_id FROM chat WHERE id='c11'").fetchone(), ("folder-two", None))
        self.assertEqual(target.execute("SELECT folder_id,share_id FROM chat WHERE id='c3'").fetchone(), (None, None))
        self.assertEqual(target.execute("SELECT folder_id,share_id FROM chat WHERE id='c4'").fetchone(), (None, None))
        self.assertEqual(
            target.execute("SELECT id,parent_id,user_id,name FROM folder ORDER BY id").fetchall(),
            [("folder-one", None, "u1", "Synthetic root"), ("folder-two", "folder-one", "u1", "Synthetic child")],
        )
        timezone_rows = target.execute(
            "SELECT settings FROM user WHERE id IN ('u4','u5','u6','u7','u8','u9','u10') ORDER BY id"
        ).fetchall()
        self.assertEqual(len(timezone_rows), 7)
        self.assertTrue(all(json.loads(row[0]).get("timezone") for row in timezone_rows))
        reset_rows = target.execute(
            "SELECT id,settings FROM user WHERE id IN ('u2','u3') ORDER BY id"
        ).fetchall()
        self.assertEqual(
            [(row[0], json.loads(row[1])) for row in reset_rows],
            [("u2", {}), ("u3", {})],
        )
        copied = json.loads(target.execute("SELECT chat FROM chat WHERE id='c17'").fetchone()[0])
        answer = copied["history"]["messages"]["a17"]
        self.assertEqual(answer["statusHistory"], [{"action": "tool", "done": True}])
        self.assertEqual(answer["usage"], {"prompt_tokens": 999, "completion_tokens": 2})
        self.assertEqual(answer["error"], {"message": "synthetic prior error"})
        target.close()
        archive = next(self.root.glob("realistic-aux-convert-target.source-archive-*/source.sqlite"))
        archived = sqlite3.connect(archive)
        self.assertEqual(archived.execute("SELECT COUNT(*) FROM api_key").fetchone()[0], 1)
        self.assertEqual(
            json.loads(archived.execute(
                "SELECT usage FROM chat_message WHERE id='c17-a17'"
            ).fetchone()[0]),
            {"prompt_tokens": 999, "completion_tokens": 2},
        )
        archived.close()
        self.assertEqual(self.source.read_bytes(), before)

    def test_cli_reports_concrete_existing_workspace_reason(self):
        existing = self.root / "existing-workspace"
        existing.mkdir()
        script = Path(coordinator.__file__)
        completed = subprocess.run([
            sys.executable, str(script), "preview", "--source-db", str(self.source),
            "--uploads-root", str(self.uploads), "--empty-old-target-template", str(self.template),
            "--workspace-dir", str(existing),
        ], text=True, capture_output=True)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(json.loads(completed.stdout)["reason"], "output_exists_or_unsafe")


    def test_cli_partial_conversion_requires_and_accepts_explicit_flag(self):
        self._add_nonfatal_blocker()
        script = Path(coordinator.__file__)
        base = [sys.executable, str(script), "convert", "--source-db", str(self.source),
                "--uploads-root", str(self.uploads), "--empty-old-target-template", str(self.template)]
        refused = subprocess.run(base + ["--workspace-dir", str(self.root / "cli-refused-ws"),
            "--new-target-dir", str(self.root / "cli-refused-target")], text=True, capture_output=True)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stdout)["reason"], "partial_copy_requires_explicit_opt_in")
        accepted = subprocess.run(base + ["--workspace-dir", str(self.root / "cli-allowed-ws"),
            "--new-target-dir", str(self.root / "cli-allowed-target"), "--allow-partial-copy"],
            text=True, capture_output=True)
        self.assertEqual(accepted.returncode, 0, accepted.stdout)
        self.assertEqual(json.loads(accepted.stdout)["status"], "converted_partial_copy_only")

    def test_missing_notes_schema_is_a_valid_zero_note_preview(self):
        db = sqlite3.connect(self.source)
        db.execute("DROP TABLE pinned_note")
        db.execute("DROP TABLE note")
        db.commit()
        db.close()
        result = self._run("preview", "no-notes")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["note_count"], result["pinned_note_count"]), (0, 0))
        stage = sqlite3.connect(self.root / "no-notes-workspace" / "core-staging.sqlite")
        self.assertIsNone(stage.execute("SELECT 1 FROM sqlite_master WHERE name='note'").fetchone())
        stage.close()

    def test_converted_target_can_be_started_as_the_direct_data_copy(self):
        db = sqlite3.connect(self.template)
        try:
            db.execute('DROP TABLE auth')
            db.execute('CREATE TABLE auth(id TEXT NOT NULL PRIMARY KEY, email TEXT, password TEXT, active INTEGER)')
            db.commit()
        finally:
            db.close()
        result = self._run("convert", "handoff")
        target = self.root / "handoff-target"
        self.assertTrue(result["ok"], result)
        original_db = (target / "webui.db").read_bytes()
        original_upload = (target / "uploads" / "f1_synthetic.html").read_bytes()
        old_static, frontend = self.root / "old-static", self.root / "frontend-static"
        old_static.mkdir(); frontend.mkdir()
        (old_static / "base.css").write_text("base")
        (frontend / "app.js").write_text("app")
        env = self.root / "operator.env"
        env.write_text("WEBUI_SECRET_KEY=synthetic-only\n"); env.chmod(0o600)
        workspace = self.root / "handoff-instance"
        args = types.SimpleNamespace(
            image="openatelier-test:local", expected_image_id=IMAGE,
            source_data=str(target), env_file=str(env), workspace=str(workspace),
            network="openatelierui-private", host_port=18080, container_port=8080,
            health_timeout=5,
        )
        docker = DockerDouble(old_static, frontend)
        with patch.object(instance.subprocess, "run", side_effect=docker), \
                patch.object(instance, "_health"), \
                patch.object(instance.os, "getuid", return_value=1000), \
                patch.object(instance.os, "getgid", return_value=1000):
            started = instance.start(args)
        self.assertEqual(started["url"], "http://127.0.0.1:18080")
        self.assertEqual((workspace / "pre-session" / "webui.db").read_bytes(), original_db)
        self.assertEqual((workspace / "data" / "uploads" / "f1_synthetic.html").read_bytes(), original_upload)
        self.assertEqual((target / "webui.db").read_bytes(), original_db)
        self.assertEqual((target / "uploads" / "f1_synthetic.html").read_bytes(), original_upload)


if __name__ == "__main__":
    unittest.main()
