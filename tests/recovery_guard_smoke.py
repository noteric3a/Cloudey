"""Exercise guarded and stock recovery archive validation without Docker."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from recovery_guard import GUARD_DIGEST, GUARD_MEMBER, MAX_GUARD_BYTES, extract, receipt_guard_digest


PAYLOAD = b'synthetic DAV recovery guard archive'
DIGEST = sha256(PAYLOAD).hexdigest()


def archive_bytes(*entries):
    stream = BytesIO()
    with tarfile.open(fileobj=stream, mode='w', format=tarfile.GNU_FORMAT) as archive:
        for name, payload, kind in entries:
            header = tarfile.TarInfo(name)
            header.type = kind
            header.size = len(payload)
            archive.addfile(header, BytesIO(payload))
    return stream.getvalue()


STOCK = ('deployment-info', b'stock deployment', tarfile.REGTYPE)
GUARD = (GUARD_MEMBER, PAYLOAD, tarfile.REGTYPE)


class RecoveryGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(tempfile.mkdtemp(prefix='cloudey-receipt-smoke-'))

    def test_legacy_archive_drains_stream_without_output(self):
        recorded = archive_bytes(STOCK)
        stream = BytesIO(recorded)
        output = self.scratch / 'stock'
        self.assertFalse(extract(stream, expected='-', output=output))
        self.assertEqual(stream.tell(), len(recorded))
        self.assertFalse(output.exists())

    def test_declared_guard_restores_exact_bytes_to_exclusive_private_file(self):
        recorded = archive_bytes(STOCK, GUARD)
        stream = BytesIO(recorded)
        output = self.scratch / 'guard'
        self.assertTrue(extract(stream, expected=DIGEST, output=output))
        self.assertEqual(stream.tell(), len(recorded))
        self.assertEqual(output.read_bytes(), PAYLOAD)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            extract(BytesIO(recorded), expected=DIGEST, output=output)

    def test_rejects_missing_unexpected_duplicate_or_invalid_guard_before_creating_output(self):
        stock = archive_bytes(STOCK)
        guarded = archive_bytes(STOCK, GUARD)
        output = self.scratch / 'rejected'
        cases = (
            (stock, DIGEST),
            (guarded, '-'),
            (guarded, '0' * 64),
            (guarded, None),
            (archive_bytes(GUARD, GUARD), DIGEST),
            (archive_bytes(('./' + GUARD_MEMBER, PAYLOAD, tarfile.REGTYPE)), DIGEST),
            (archive_bytes((GUARD_MEMBER, b'', tarfile.SYMTYPE)), DIGEST),
            (archive_bytes((GUARD_MEMBER, b'', tarfile.FIFOTYPE)), DIGEST),
            (archive_bytes((GUARD_MEMBER, b'a' * (MAX_GUARD_BYTES + 1), tarfile.REGTYPE)), DIGEST),
            (guarded + guarded, DIGEST),
            (guarded[:3 * tarfile.BLOCKSIZE], DIGEST),
        )
        for index, (recorded, expected) in enumerate(cases):
            with self.subTest(index=index), self.assertRaises((ValueError, tarfile.TarError)):
                extract(BytesIO(recorded), expected=expected, output=output)
            self.assertFalse(output.exists())

    def test_receipt_guard_is_optional_and_explicit_values_must_be_digests(self):
        self.assertIsNone(receipt_guard_digest({}))
        self.assertEqual(receipt_guard_digest({GUARD_DIGEST: DIGEST}), DIGEST)
        for invalid in (None, False, '', '-', DIGEST.upper(), 'a' * 65):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                receipt_guard_digest({GUARD_DIGEST: invalid})


if __name__ == '__main__':
    unittest.main()
