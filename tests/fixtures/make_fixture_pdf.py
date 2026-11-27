"""Regenerate tests/fixtures/sources/demo_consultation.pdf (synthetic text-layer PDF).

Run: python tests/fixtures/make_fixture_pdf.py
Writes a minimal PDF by hand so no PDF-writing dependency is needed.
"""
from __future__ import annotations

from pathlib import Path

PAGES = [
    [
        "SYNTHETIC FIXTURE - Example TSO (synthetic)",
        "Consultation report on FCR technical conditions for BSPs",
        "Published 14 July 2026. This report lists non-confidential replies.",
    ],
    [
        "Reply 1: Demo Battery Company",
        "SYNTHETIC FIXTURE. Demo Battery Company requests that the prequalification",
        "requirements for smaller assets below 1 MW be reviewed, because the current",
        "test duration is disproportionate for battery storage. Demo Battery Company",
        "supports the proposal on the condition that aggregated portfolios can be",
        "prequalified together.",
    ],
    [
        "Reply 2: Other Fixture Co",
        "SYNTHETIC FIXTURE. Other Fixture Co opposes the proposed change to the",
        "FCR settlement rules and asks for a transition period. Other Fixture Co",
        "operates a 50 MWh battery portfolio.",
    ],
]


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(pages: list[list[str]]) -> bytes:
    objects: list[bytes] = []
    n_pages = len(pages)
    # 1 catalog, 2 pages, 3 font, then (page, content) pairs
    page_ids = [4 + 2 * i for i in range(n_pages)]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, lines in enumerate(pages):
        content_id = page_ids[i] + 1
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        ops = ["BT", "/F1 11 Tf", "14 TL", "50 790 Td"]
        for line in lines:
            ops.append(f"({_esc(line)}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


if __name__ == "__main__":
    target = Path(__file__).parent / "sources" / "demo_consultation.pdf"
    target.write_bytes(build_pdf(PAGES))
    print(f"wrote {target}")
