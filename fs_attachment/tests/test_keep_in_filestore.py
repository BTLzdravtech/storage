# Copyright 2026 BTL
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
import hashlib
import io
import os
import shutil
import tempfile
import uuid
from collections import namedtuple
from unittest import mock

import psycopg2
from PIL import Image

from odoo.exceptions import AccessError
from odoo.tests import HttpCase

from .common import MyException, TestFSAttachmentCommon

LIMIT = 100


def sha1(data):
    return hashlib.sha1(data).hexdigest()


class KeepInFilestoreCase(TestFSAttachmentCommon):
    """The temp backend stands in for S3: default storage with force-db rules."""

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("ir_attachment.location", "file")
        self.temp_backend.use_as_default_for_attachments = True
        self.temp_backend.force_db_for_default_attachment_rules = (
            f'{{"image/": {LIMIT}, "application/javascript": 0, "text/css": 0}}'
        )
        self.Attachment = self.env["ir.attachment"]
        self.patch(self.env.cr, "commit", lambda: None)
        # A private filestore per test. These tests run the filestore GC inside their
        # own uncommitted transaction; on the real filestore it would also collect the
        # files of rows the test touched (force_storage() rewrites every attachment),
        # and the rollback restores those rows but not their files.
        self.filestore = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.filestore)
        self.patch(type(self.Attachment), "_filestore", lambda model: self.filestore)
        self.nonce = uuid.uuid4().hex.encode()
        self.small = self._bytes(b"\x89PNG small image")
        self.big = self._bytes(b"\x89PNG big image") + b"x" * (LIMIT * 2)

    def _bytes(self, prefix):
        return prefix + b" " + self.nonce

    # helpers ---------------------------------------------------------------------------

    def _local_path(self, data):
        return self.Attachment._full_path(self.Attachment._filestore_fname(sha1(data)))

    def _assert_in_filestore(self, attachment, data):
        attachment.invalidate_recordset()
        self.assertEqual(attachment.store_fname, f"{sha1(data)[:2]}/{sha1(data)}")
        self.assertFalse(attachment.db_datas)
        with open(self._local_path(data), "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(attachment.raw, data)

    def _storage_files(self):
        return os.listdir(self.temp_dir)

    def _gc(self):
        self.env.flush_all()
        self.Attachment._gc_file_store_unsafe()

    def _row(self, attachment):
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT store_fname, db_datas, checksum FROM ir_attachment WHERE id = %s",
            (attachment.id,),
        )
        store_fname, db_datas, checksum = self.env.cr.fetchone()
        return store_fname, db_datas and bytes(db_datas), checksum


class TestKeepInFilestore(KeepInFilestoreCase):
    # where new content goes ------------------------------------------------------------

    def test_filestore_fname_matches_core_layout(self):
        checksum = sha1(self.small)
        self.assertEqual(
            self.Attachment._filestore_fname(checksum),
            self.Attachment._get_path(self.small, checksum)[0],
        )

    def test_small_image_goes_to_filestore_not_db_nor_storage(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        self.assertEqual(attachment.mimetype, "image/png")
        self._assert_in_filestore(attachment, self.small)
        self.assertEqual(self._storage_files(), [], "no useless object-storage write")

    def test_big_image_goes_to_storage(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.big})
        self.assertTrue(attachment.store_fname.startswith("tmp_dir://"))
        self.assertFalse(os.path.exists(self._local_path(self.big)))
        self.assertEqual(attachment.raw, self.big)

    def test_assets_go_to_filestore(self):
        js = self.Attachment.create(
            {"name": "a.js", "raw": self._bytes(b"var a = 1;" * 50), "mimetype": "application/javascript"}
        )
        css = self.Attachment.create({"name": "a.css", "raw": self._bytes(b"a{}" * 100)})
        self._assert_in_filestore(js, self._bytes(b"var a = 1;" * 50))
        self._assert_in_filestore(css, self._bytes(b"a{}" * 100))

    def test_db_location_keeps_rule_matches_in_db(self):
        self.env["ir.config_parameter"].sudo().set_param("ir_attachment.location", "db")
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        self.assertFalse(attachment.store_fname)
        self.assertEqual(attachment.db_datas, self.small)
        self.assertFalse(os.path.exists(self._local_path(self.small)))

    def test_storage_disabled_goes_to_filestore(self):
        with mock.patch.dict(os.environ, {"DISABLE_ATTACHMENT_STORAGE": "1"}):
            attachment = self.Attachment.create({"name": "a.txt", "raw": self._bytes(b"plain text")})
            self._assert_in_filestore(attachment, self._bytes(b"plain text"))

    def test_attachment_on_image_field(self):
        partner = self.env["res.partner"].create({"name": "p"})
        attachment = self.Attachment.create(
            {
                "name": "image_1920",
                "raw": self.small,
                "mimetype": "image/png",
                "res_model": "res.partner",
                "res_id": partner.id,
                "res_field": "image_1920",
            }
        )
        self._assert_in_filestore(attachment, self.small)

    # content changes -------------------------------------------------------------------

    def test_rewrite_between_filestore_and_storage(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        self._assert_in_filestore(attachment, self.small)

        attachment.raw = self.big
        self.assertTrue(attachment.store_fname.startswith("tmp_dir://"))
        self.assertEqual(attachment.raw, self.big)
        # the small file is now garbage and the GC collects it
        self._gc()
        self.assertFalse(os.path.exists(self._local_path(self.small)))

        attachment.raw = self.small
        self._assert_in_filestore(attachment, self.small)
        self._gc()
        self._assert_in_filestore(attachment, self.small)

    def test_rewrite_mimetype_change(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        attachment.write({"name": "a.bin", "mimetype": "application/octet-stream", "raw": self.small})
        self.assertTrue(attachment.store_fname.startswith("tmp_dir://"))
        self.assertEqual(attachment.raw, self.small)
        self._gc()
        self.assertFalse(os.path.exists(self._local_path(self.small)))

    def test_same_bytes_filestore_and_storage_in_one_create(self):
        image, binary = self.Attachment.create(
            [
                {"name": "a.png", "raw": self.small},
                {"name": "a.bin", "raw": self.small},
            ]
        )
        self._assert_in_filestore(image, self.small)
        self.assertTrue(binary.store_fname.startswith("tmp_dir://"))
        binary.invalidate_recordset()
        self.assertEqual(binary.raw, self.small)

    def test_file_like_adapter_new_version(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        with attachment.open("wb") as f:
            f.write(b"new")
        self.assertEqual(attachment.raw, b"new")

    def test_copy(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        copy = attachment.copy()
        self._assert_in_filestore(copy, self.small)
        attachment.unlink()
        self._gc()
        self._assert_in_filestore(copy, self.small)

    # garbage collection ----------------------------------------------------------------

    def test_shared_filestore_file_survives_gc_until_last_reference(self):
        first, second = self.Attachment.create(
            [{"name": "a.png", "raw": self.small}, {"name": "b.png", "raw": self.small}]
        )
        self.assertEqual(first.store_fname, second.store_fname)
        first.unlink()
        self._gc()
        self._assert_in_filestore(second, self.small)
        second.unlink()
        self._gc()
        self.assertFalse(os.path.exists(self._local_path(self.small)))

    def test_gc_runs_with_object_storage_as_default(self):
        kept = self.Attachment.create({"name": "a.png", "raw": self.small})
        orphan = self._bytes(b"\x89PNG orphan")
        self.Attachment.with_context(storage_location="file")._file_write(orphan, sha1(orphan))
        self.assertTrue(os.path.exists(self._local_path(orphan)))
        self.env.flush_all()
        self.Attachment._gc_file_store()
        self.assertFalse(os.path.exists(self._local_path(orphan)))
        self._assert_in_filestore(kept, self.small)

    def test_gc_is_autovacuum(self):
        self.assertTrue(getattr(type(self.Attachment)._gc_file_store, "_autovacuum", False))

    def test_rollback_create_leaves_only_garbage(self):
        data = self._bytes(b"\x89PNG rolled back")
        try:
            with self.env.cr.savepoint():
                self.Attachment.create({"name": "a.png", "raw": data})
                self.env.flush_all()
                self.assertTrue(os.path.exists(self._local_path(data)))
                raise MyException("dummy")
        except MyException:
            pass
        self._gc()
        self.assertFalse(os.path.exists(self._local_path(data)))

    def test_rollback_write_keeps_original(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        try:
            with self.env.cr.savepoint():
                attachment.raw = self._bytes(b"\x89PNG other")
                self.env.flush_all()
                raise MyException("dummy")
        except MyException:
            pass
        attachment.invalidate_recordset()
        self._gc()
        self._assert_in_filestore(attachment, self.small)

    # existing movers must never unlink shared filestore files --------------------------

    def test_force_storage_keeps_rule_matched_files(self):
        attachment = self.Attachment.create({"name": "a.png", "raw": self.small})
        self.Attachment.force_storage()
        self._assert_in_filestore(attachment, self.small)
        self._gc()
        self._assert_in_filestore(attachment, self.small)

    def test_pdf_cron_keeps_file_shared_with_an_image(self):
        shared = self._bytes(b"%PDF shared bytes")
        pdf = self.Attachment.with_context(storage_location="file").create(
            {"name": "a.pdf", "raw": shared}
        )
        image = self.Attachment.create(
            {"name": "a.png", "raw": shared, "mimetype": "image/png"}
        )
        self.assertEqual(pdf.store_fname, image.store_fname)
        self.Attachment.move_attachments_to_store(["application/pdf"], limit=1000)
        pdf.invalidate_recordset()
        self.assertTrue(pdf.store_fname.startswith("tmp_dir://"))
        self.assertEqual(pdf.raw, shared)
        self._gc()
        self._assert_in_filestore(image, shared)


class TestMoveDbAttachmentsToFilestore(KeepInFilestoreCase):
    """Rows put in the database by the previous behaviour, moved by the cron method."""

    def setUp(self):
        super().setUp()
        self.progress_calls = []
        Cron = type(self.env["ir.cron"])
        calls = self.progress_calls

        def fake_progress(cron, processed=0, *, remaining=None, deactivate=False):
            calls.append(deactivate)
            return float("inf")

        self.patch(Cron, "_commit_progress", fake_progress)

    def _db_row(self, name, data, **vals):
        """Create an attachment where the old code put it: content in db_datas."""
        params = self.env["ir.config_parameter"].sudo()
        params.set_param("ir_attachment.location", "db")
        attachment = self.Attachment.create({"name": name, "raw": data, **vals})
        params.set_param("ir_attachment.location", "file")
        # rows outside the rules did not go to the database: put them there
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE ir_attachment SET store_fname = NULL, db_datas = %s WHERE id = %s",
            (data, attachment.id),
        )
        attachment.invalidate_recordset()
        self.assertEqual(self._row(attachment)[:2], (None, data))
        return attachment

    def _run(self):
        self.progress_calls.clear()
        self.Attachment._move_db_attachments_to_filestore()
        self.env.invalidate_all()
        return self.progress_calls[-1] if self.progress_calls else None

    def test_two_phases_then_deactivate(self):
        image = self._db_row("a.png", self.small)
        js_data = self._bytes(b"var b = 2;")
        js = self._db_row("a.js", js_data, mimetype="application/javascript")
        self.assertEqual(self._row(image)[:2], (None, self.small))

        self.assertFalse(self._run())
        # phase 1: file written, database copy still there
        for att, data in ((image, self.small), (js, js_data)):
            store_fname, db_datas, _checksum = self._row(att)
            self.assertEqual(store_fname, self.Attachment._filestore_fname(sha1(data)))
            self.assertEqual(db_datas, data)
            self.assertEqual(att.raw, data)

        self.assertFalse(self._run())
        # phase 2: verified file, database copy dropped
        self._assert_in_filestore(image, self.small)
        self._assert_in_filestore(js, js_data)
        with image.open("rb") as f:
            self.assertEqual(f.read(), self.small)

        self.assertTrue(self._run(), "nothing left: the cron deactivates itself")

    def test_file_lost_between_phases_is_restored(self):
        image = self._db_row("a.png", self.small)
        self._run()
        os.unlink(self._local_path(self.small))
        self._run()
        store_fname, db_datas, _checksum = self._row(image)
        self.assertEqual(db_datas, self.small, "copy kept while the file was missing")
        self.assertTrue(os.path.exists(self._local_path(self.small)))
        self._run()
        self._assert_in_filestore(image, self.small)

    def test_file_damaged_between_phases_is_restored(self):
        image = self._db_row("a.png", self.small)
        self._run()
        with open(self._local_path(self.small), "wb") as f:
            f.write(b"damaged")
        self._run()
        self.assertEqual(self._row(image)[1], self.small)
        self._run()
        self._assert_in_filestore(image, self.small)

    def test_checksum_mismatch_is_left_alone(self):
        image = self._db_row("a.png", self.small)
        self.env.cr.execute(
            "UPDATE ir_attachment SET checksum = %s WHERE id = %s", ("0" * 40, image.id)
        )
        self._run()
        self._run()
        self.assertEqual(self._row(image), (None, self.small, "0" * 40))

    def test_rows_outside_the_rules_are_left_alone(self):
        pdf_data = self._bytes(b"%PDF in db")
        pdf = self._db_row("a.pdf", pdf_data)
        big = self._db_row("big.png", self.big)
        self.assertTrue(self._run())
        self.assertEqual(self._row(pdf)[:2], (None, pdf_data))
        self.assertEqual(self._row(big)[:2], (None, self.big))

    def test_different_existing_file_is_a_skip(self):
        image = self._db_row("a.png", self.small)
        path = self._local_path(self.small)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"someone else's bytes")
        self._run()
        self.assertEqual(self._row(image)[:2], (None, self.small))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"someone else's bytes")

    def test_identical_existing_file_is_shared(self):
        local = self.Attachment.create({"name": "a.png", "raw": self.small})
        image = self._db_row("b.png", self.small)
        self._run()
        self._run()
        self._assert_in_filestore(image, self.small)
        self._assert_in_filestore(local, self.small)

    def test_failed_verification_keeps_database_copy(self):
        image = self._db_row("a.png", self.small)
        Attachment = type(self.Attachment)
        real = Attachment._filestore_file_checksum
        calls = []

        def lying_checksum(model, fname):
            calls.append(fname)
            # first call: "no file yet"; the post-write verification then lies
            return real(model, fname) if len(calls) == 1 else "bad"

        with mock.patch.object(Attachment, "_filestore_file_checksum", lying_checksum):
            self._run()
        self.assertEqual(self._row(image)[:2], (None, self.small))

    def test_crash_while_writing_leaves_no_partial_file(self):
        image = self._db_row("a.png", self.small)
        with mock.patch(
            "odoo.addons.fs_attachment.models.ir_attachment.os.fsync",
            side_effect=OSError("disk gone"),
        ):
            self._run()
        self.assertEqual(self._row(image)[:2], (None, self.small))
        path = self._local_path(self.small)
        self.assertFalse(os.path.exists(path))
        leftovers = [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_image_field_rows_are_moved(self):
        partner = self.env["res.partner"].create({"name": "p"})
        image = self._db_row(
            "image_128",
            self.small,
            mimetype="image/png",
            res_model="res.partner",
            res_id=partner.id,
            res_field="image_128",
        )
        self._run()
        self._run()
        self._assert_in_filestore(image, self.small)

    def test_spent_cron_budget_still_moves_one_batch(self):
        first = self._db_row("a.png", self.small)
        second_data = self._bytes(b"\x89PNG second image")
        second = self._db_row("b.png", second_data)
        deactivations = []

        def budget_spent(cron, processed=0, *, remaining=None, deactivate=False):
            deactivations.append(deactivate)
            return 0

        self.patch(type(self.env["ir.cron"]), "_commit_progress", budget_spent)
        self.Attachment._move_db_attachments_to_filestore(batch_size=1)
        self.env.invalidate_all()
        fname = self.Attachment._filestore_fname(sha1(self.small))
        self.assertEqual(self._row(first)[0], fname)
        self.assertIsNone(self._row(second)[0], "the run stops after the batch")
        self.assertFalse(any(deactivations))

    def test_low_disk_space_pauses_without_deactivating(self):
        image = self._db_row("a.png", self.small)
        usage = namedtuple("usage", "total used free")(10, 10, 0)
        with mock.patch(
            "odoo.addons.fs_attachment.models.ir_attachment.shutil.disk_usage",
            return_value=usage,
        ):
            self.assertFalse(self._run())
        self.assertEqual(self._row(image)[:2], (None, self.small))

    def test_locked_rows_keep_the_cron_alive(self):
        image = self._db_row("a.png", self.small)
        Attachment = type(self.Attachment)

        def always_locked(model, attachment_id, copied, stats):
            stats["locked"] += 1

        with mock.patch.object(Attachment, "_filestore_lock_row", always_locked):
            self.assertFalse(self._run())
        self.assertEqual(self._row(image)[:2], (None, self.small))
        self._run()
        self._run()
        self._assert_in_filestore(image, self.small)

    def test_concurrent_update_is_retried_next_run(self):
        image = self._db_row("a.png", self.small)
        cr = self.env.cr
        real_execute = type(cr).execute

        def execute(cursor, query, params=None, log_exceptions=True):
            if "FOR UPDATE SKIP LOCKED" in str(query):
                raise psycopg2.errors.SerializationFailure("concurrent update")
            return real_execute(cursor, query, params, log_exceptions)

        with mock.patch.object(type(cr), "execute", execute):
            self.assertFalse(self._run())
        self.assertEqual(self._row(image)[:2], (None, self.small))

    def test_nothing_happens_without_object_storage_default(self):
        image = self._db_row("a.png", self.small)
        self.temp_backend.use_as_default_for_attachments = False
        self._run()
        self.assertEqual(self._row(image)[:2], (None, self.small))

    def test_requires_admin(self):
        with self.assertRaises(AccessError):
            self.Attachment.with_user(self.demo_user)._move_db_attachments_to_filestore()


class TestServeFromFilestore(HttpCase):
    """What users get over HTTP, with an object storage as default."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp_dir = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.temp_dir)
        cls.backend = cls.env["fs.storage"].create(
            {
                "name": "Object storage stand-in",
                "protocol": "file",
                "code": "tmp_http",
                "directory_path": cls.temp_dir,
                "use_as_default_for_attachments": True,
                "force_db_for_default_attachment_rules": '{"image/": 10000000}',
            }
        )
        cls.env["ir.config_parameter"].sudo().set_param("ir_attachment.location", "file")

    def setUp(self):
        super().setUp()
        self.patch(self.env.cr, "commit", lambda: None)
        self.patch(type(self.env["ir.cron"]), "_commit_progress", lambda *a, **kw: float("inf"))
        self.authenticate("admin", "admin")
        # unique pixels per run: the filestore outlives the test transaction
        buffer = io.BytesIO()
        Image.new("RGB", (64, 64), "#" + uuid.uuid4().hex[:6]).save(buffer, "PNG")
        self.png = buffer.getvalue()

    def _get(self, url):
        response = self.url_open(url)
        response.raise_for_status()
        return response.content

    def _assert_served(self, attachment):
        self.assertEqual(self._get(f"/web/image/{attachment.id}"), self.png)
        self.assertEqual(self._get(f"/web/content/{attachment.id}"), self.png)

    def test_new_upload_is_served_from_filestore(self):
        attachment = self.env["ir.attachment"].create({"name": "a.png", "raw": self.png})
        self.assertFalse(attachment.store_fname.startswith("tmp_http://"))
        self.assertFalse(attachment.db_datas)
        self._assert_served(attachment)

    def test_migrated_attachment_is_served_at_every_step(self):
        params = self.env["ir.config_parameter"].sudo()
        params.set_param("ir_attachment.location", "db")
        attachment = self.env["ir.attachment"].create({"name": "a.png", "raw": self.png})
        params.set_param("ir_attachment.location", "file")
        self.assertFalse(attachment.store_fname)
        self._assert_served(attachment)

        Attachment = self.env["ir.attachment"]
        Attachment._move_db_attachments_to_filestore()
        attachment.invalidate_recordset()
        self.assertTrue(attachment.store_fname and attachment.db_datas)
        self._assert_served(attachment)

        Attachment._move_db_attachments_to_filestore()
        attachment.invalidate_recordset()
        self.assertFalse(attachment.db_datas)
        self._assert_served(attachment)
