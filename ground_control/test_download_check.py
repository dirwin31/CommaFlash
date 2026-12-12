import hashlib
import io
import json
import lzma
import struct
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from . import download_check as check


def sha(data):
    return hashlib.sha256(data).hexdigest()


def response(data):
    stream = io.BytesIO(data)
    stream.headers = {"Content-Length": str(len(data))}
    return stream


def manifest(family):
    return [{"name": name, "size": 1, "hash": sha(name.encode()), "hash_raw": sha((name + family).encode()),
             "has_ab": True, "sparse": False, "url": f"https://images.test/{family}/{name}"}
            for name in check.PARTITIONS]


class DownloadCheckTests(unittest.TestCase):
    def test_one_commit_for_both_manifests_and_correct_model(self):
        revision = "a" * 40
        for model, family in check.MODELS.items():
            opener = Mock()
            opener.open.side_effect = [response(json.dumps({"sha": revision}).encode()),
                                       response(b'  export AGNOS_VERSION="20.8.3"\n'),
                                       response(json.dumps(manifest("main")).encode()),
                                       response(json.dumps(manifest("c3")).encode())]
            commit, version, images = check.resolve(opener, "testing", model)
            self.assertEqual((commit, version), (revision, "20.8.3"))
            self.assertEqual(tuple(images), check.PARTITIONS)
            self.assertEqual(images["abl"].urls, (f"https://images.test/{family}/abl",))
            for call in opener.open.call_args_list[1:]:
                self.assertIn("/" + revision + "/", call.args[0])

    def test_invalid_sources_and_duplicate_names_are_rejected(self):
        for changes in ({"url": "http://unsafe.test"}, {"fallback_urls": ["http://unsafe.test"]},
                        {"has_ab": False}, {"size": -1}, {"hash": "wrong"}, {"name": "system"}):
            rows = manifest("main")
            rows[0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                check.parse_manifest(json.dumps(rows))

    def test_raw_image_retries_after_truncation_and_corruption(self):
        raw = b"boot" * check.CHUNK
        compressed = lzma.compress(raw)
        image = check.StockImage("boot", ("https://a", "https://b", "https://c"), False, sha(raw), len(raw), sha(raw))
        opener = Mock()
        opener.open.side_effect = [response(compressed[:-10]), response(lzma.compress(b"bad")), response(compressed)]
        self.assertEqual(check.check_image(opener, image, Mock()), len(compressed))
        self.assertEqual(opener.open.call_count, 3)

    def test_reject_bad_hash_size_trailing_data_and_transport_length(self):
        raw = b"fixture"
        data = lzma.compress(raw)
        image = check.StockImage("boot", ("https://a",), False, sha(raw), len(raw), sha(raw))
        for candidate, body, length in ((replace(image, raw_sha256="0"*64), data, len(data)),
                                        (replace(image, decoded_sha256="0"*64), data, len(data)),
                                        (replace(image, raw_size=2), data, len(data)),
                                        (image, data + b"!", len(data) + 1),
                                        (image, data, len(data) + 1)):
            opener = Mock()
            reply = response(body)
            reply.headers["Content-Length"] = str(length)
            opener.open.return_value = reply
            with self.assertRaisesRegex(ValueError, "failed on every source"):
                check.check_image(opener, candidate, Mock())

    def test_sparse_image_checks_both_hashes_without_saving(self):
        raw = b"abcd" * 2048
        sparse = (struct.pack("<I4H4I", 0xED26FF3A, 1, 0, 28, 12, 4096, 2, 2, 0)
                  + struct.pack("<2H2I", 0xCAC1, 0, 1, 4108) + raw[:4096]
                  + struct.pack("<2H2I", 0xCAC2, 0, 1, 16) + b"abcd")
        data = lzma.compress(sparse)
        image = check.StockImage("system", ("https://a",), True, sha(sparse), len(raw), sha(raw))
        opener = Mock()
        reply = response(data)
        reply.headers.clear()
        opener.open.return_value = reply
        with patch("builtins.open", side_effect=AssertionError("Unexpected file access")):
            self.assertEqual(check.check_image(opener, image, Mock()), len(data))

    def test_model_mismatch_fails_before_network(self):
        with (patch.object(check, "MODEL_FILE") as model, patch.object(check, "check") as run,
              patch("sys.argv", ["check", "--model", "comma mici"]), patch("sys.stderr", io.StringIO())):
            model.read_text.return_value = "comma tici\0"
            with self.assertRaises(SystemExit) as stopped:
                check.main()
            self.assertEqual(stopped.exception.code, 1)
            run.assert_not_called()
