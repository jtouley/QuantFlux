"""Synthetic SEC data set files: invented filers and issuers, never real filings."""

import hashlib
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from covenant.lake.accept import accept_load
from covenant.lake.store import Load, RawFetch

from quantflux_research.project import context
from quantflux_research.registry import load_catalog


def tsv(header: list[str], rows: list[list[str]]) -> str:
    return "\n".join("\t".join(line) for line in [header, *rows]) + "\n"


def zipped(members: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in members.items():
            archive.writestr(name, text)
    return buffer.getvalue()


SUBMISSION = [
    "ACCESSION_NUMBER",
    "FILING_DATE",
    "PERIOD_OF_REPORT",
    "DOCUMENT_TYPE",
    "ISSUERCIK",
    "ISSUERNAME",
    "ISSUERTRADINGSYMBOL",
    "AFF10B5ONE",
]
OWNER = [
    "ACCESSION_NUMBER",
    "RPTOWNERCIK",
    "RPTOWNERNAME",
    "RPTOWNER_RELATIONSHIP",
    "RPTOWNER_TITLE",
]
NONDERIV = [
    "ACCESSION_NUMBER",
    "NONDERIV_TRANS_SK",
    "SECURITY_TITLE",
    "TRANS_DATE",
    "TRANS_FORM_TYPE",
    "TRANS_CODE",
    "TRANS_SHARES",
    "TRANS_PRICEPERSHARE",
    "TRANS_ACQUIRED_DISP_CD",
    "SHRS_OWND_FOLWNG_TRANS",
    "DIRECT_INDIRECT_OWNERSHIP",
]


def form345(extra_owner_rows: list[list[str]] | None = None) -> bytes:
    """Three filings on issuer ZZZQ (CIK 0000000042) and one on YYYQ."""
    submissions = [
        [
            "0000000001-26-000001",
            "02-JUL-2026",
            "30-JUN-2026",
            "4",
            "0000000042",
            "Synthetic Widgets Inc",
            "zzzq ",
            "0",
        ],
        [
            "0000000001-26-000002",
            "10-JUL-2026",
            "08-JUL-2026",
            "4",
            "0000000042",
            "Synthetic Widgets Inc",
            "ZZZQ",
            "true",
        ],
        [
            "0000000001-26-000003",
            "20-JUL-2026",
            "17-JUL-2026",
            "4",
            "0000000042",
            "Synthetic Widgets Inc",
            "ZZZQ",
            "",
        ],
        [
            "0000000001-26-000004",
            "03-JUL-2026",
            "01-JUL-2026",
            "4",
            "0000000077",
            "Example Gadgets Corp",
            "YYYQ",
            "0",
        ],
        [
            "0000000001-26-000005",
            "03-JUL-2026",
            "01-JUL-2026",
            "3",
            "0000000042",
            "Synthetic Widgets Inc",
            "ZZZQ",
            "",
        ],
    ]
    owners = [
        ["0000000001-26-000001", "0000000901", "Officer One", "Officer", "CEO"],
        ["0000000001-26-000002", "0000000902", "Director Two", "Director", ""],
        [
            "0000000001-26-000002",
            "0000000903",
            "Officer Three",
            "Director,Officer",
            "CFO",
        ],
        ["0000000001-26-000003", "0000000904", "Holder Four", "TenPercentOwner", ""],
        ["0000000001-26-000004", "0000000905", "Other Five", "Other", ""],
        ["0000000001-26-000005", "0000000906", "Director Six", "Director", ""],
        *(extra_owner_rows or []),
    ]
    trans = [
        [
            "0000000001-26-000001",
            "11",
            "Common Stock",
            "30-JUN-2026",
            "4",
            "P",
            "1000",
            "10.5",
            "A",
            "5000",
            "D",
        ],
        [
            "0000000001-26-000001",
            "12",
            "Common Stock",
            "30-JUN-2026",
            "4",
            "S",
            "200",
            "11",
            "D",
            "4800",
            "D",
        ],
        [
            "0000000001-26-000002",
            "13",
            "Common Stock",
            "08-JUL-2026",
            "4",
            "S",
            "300",
            "12",
            "D",
            "100",
            "I",
        ],
        [
            "0000000001-26-000002",
            "14",
            "Common Stock",
            "08-JUL-2026",
            "4",
            "M",
            "50",
            "",
            "A",
            "150",
            "D",
        ],
        [
            "0000000001-26-000003",
            "15",
            "Common Stock",
            "17-JUL-2026",
            "4",
            "P",
            "400",
            "9",
            "A",
            "900",
            "D",
        ],
        [
            "0000000001-26-000004",
            "16",
            "Common Stock",
            "01-JUL-2026",
            "4",
            "P",
            "70",
            "3",
            "A",
            "70",
            "D",
        ],
    ]
    return zipped(
        {
            "SUBMISSION.tsv": tsv(SUBMISSION, submissions),
            "REPORTINGOWNER.tsv": tsv(OWNER, owners),
            "NONDERIV_TRANS.tsv": tsv(NONDERIV, trans),
        }
    )


SUB13F = ["ACCESSION_NUMBER", "FILING_DATE", "SUBMISSIONTYPE", "CIK", "PERIODOFREPORT"]
COVER = [
    "ACCESSION_NUMBER",
    "REPORTCALENDARORQUARTER",
    "ISAMENDMENT",
    "AMENDMENTTYPE",
    "FILINGMANAGER_NAME",
    "REPORTTYPE",
]
INFO = [
    "ACCESSION_NUMBER",
    "INFOTABLE_SK",
    "NAMEOFISSUER",
    "TITLEOFCLASS",
    "CUSIP",
    "VALUE",
    "SSHPRNAMT",
    "SSHPRNAMTTYPE",
    "PUTCALL",
    "INVESTMENTDISCRETION",
]
CUSIP = "000000AA0"


PEERS = "000000ZZ0"


def form13f() -> bytes:
    """Three managers over two quarters; one restatement, and one notice to skip.

    Five more managers hold only PEERS, and so do the three, so that each filing's
    prices can be compared with the four others a peer price takes."""
    subs = [
        ["0000000002-26-000001", "14-MAY-2026", "13F-HR", "0000000801", "31-MAR-2026"],
        ["0000000002-26-000002", "15-MAY-2026", "13F-HR", "0000000802", "31-MAR-2026"],
        ["0000000002-26-000003", "10-AUG-2026", "13F-HR", "0000000801", "30-JUN-2026"],
        ["0000000002-26-000004", "12-AUG-2026", "13F-HR", "0000000802", "30-JUN-2026"],
        ["0000000002-26-000005", "13-AUG-2026", "13F-HR", "0000000803", "30-JUN-2026"],
        [
            "0000000002-26-000006",
            "20-AUG-2026",
            "13F-HR/A",
            "0000000801",
            "30-JUN-2026",
        ],
        ["0000000002-26-000007", "11-AUG-2026", "13F-NT", "0000000804", "30-JUN-2026"],
    ]
    cover = [
        [
            "0000000002-26-000001",
            "31-MAR-2026",
            "",
            "",
            "Manager A",
            "13F HOLDINGS REPORT",
        ],
        [
            "0000000002-26-000002",
            "31-MAR-2026",
            "N",
            "",
            "Manager B",
            "13F HOLDINGS REPORT",
        ],
        [
            "0000000002-26-000003",
            "30-JUN-2026",
            "N",
            "",
            "Manager A",
            "13F HOLDINGS REPORT",
        ],
        [
            "0000000002-26-000004",
            "30-JUN-2026",
            "N",
            "",
            "Manager B",
            "13F HOLDINGS REPORT",
        ],
        [
            "0000000002-26-000005",
            "30-JUN-2026",
            "N",
            "",
            "Manager C",
            "13F HOLDINGS REPORT",
        ],
        [
            "0000000002-26-000006",
            "30-JUN-2026",
            "Y",
            "RESTATEMENT",
            "Manager A",
            "13F HOLDINGS REPORT",
        ],
        ["0000000002-26-000007", "30-JUN-2026", "N", "", "Manager D", "13F NOTICE"],
    ]
    info = [
        [
            "0000000002-26-000001",
            "1",
            "SYNTHETIC WIDGETS",
            "COM",
            CUSIP.lower(),
            "100000",
            "1000",
            "SH",
            "",
            "SOLE",
        ],
        [
            "0000000002-26-000002",
            "2",
            "SYNTHETIC WIDGETS",
            "COM",
            CUSIP,
            "50000",
            "500",
            "SH",
            "",
            "SOLE",
        ],
        [
            "0000000002-26-000003",
            "3",
            "SYNTHETIC WIDGETS",
            "COM",
            CUSIP,
            "120000",
            "1200",
            "SH",
            "",
            "SOLE",
        ],
        [
            "0000000002-26-000004",
            "4",
            "SYNTHETIC WIDGETS",
            "COM",
            CUSIP,
            "60000",
            "600",
            "SH",
            "",
            "SOLE",
        ],
        [
            "0000000002-26-000004",
            "5",
            "SYNTHETIC WIDGETS",
            "CALL",
            CUSIP,
            "9000",
            "90",
            "SH",
            "Call",
            "SOLE",
        ],
        [
            "0000000002-26-000005",
            "6",
            "SYNTHETIC WIDGETS",
            "COM",
            CUSIP,
            "30000",
            "300",
            "SH",
            "",
            "SOLE",
        ],
        [
            "0000000002-26-000006",
            "7",
            "SYNTHETIC WIDGETS",
            "COM",
            CUSIP,
            "999999",
            "9999",
            "SH",
            "",
            "SOLE",
        ],
    ]
    for n, (filed, quarter) in enumerate(
        [("14-MAY-2026", "31-MAR-2026")] * 5 + [("11-AUG-2026", "30-JUN-2026")] * 5
    ):
        filing, manager = f"0000000002-26-0001{n:02}", f"00000009{n % 5:02}"
        subs.append([filing, filed, "13F-HR", manager, quarter])
        cover.append([filing, quarter, "N", "", "Peer", "13F HOLDINGS REPORT"])
    for key, filing in enumerate(sub[0] for sub in subs if sub[2] != "13F-NT"):
        line = [filing, str(100 + key), "SYNTHETIC PEERS", "COM", PEERS, "2000", "100"]
        info.append([*line, "SH", "", "SOLE"])
    return zipped(
        {
            "SUBMISSION.tsv": tsv(SUB13F, subs),
            "COVERPAGE.tsv": tsv(COVER, cover),
            "INFOTABLE.tsv": tsv(INFO, info),
        }
    )


def store(lake: Path, source_id: str, period: str, raw: bytes) -> Load:
    """One archive as a load that passed ingestion's own check of it."""
    given = context(load_catalog()[source_id], lake)
    fetched = datetime(2026, 11, 1, tzinfo=UTC)
    url = f"https://www.sec.gov/files/structureddata/data/test/{period}"
    fetch = RawFetch(url, raw, hashlib.sha256(raw).hexdigest(), fetched)
    return accept_load(given, {"period": period}, [fetch], given.config)


def synthetic_lake(lake: Path) -> None:
    store(lake, "sec-insider-transactions", "2026q3_form345.zip", form345())
    store(
        lake,
        "sec-form13f",
        "01jun2026-31aug2026_form13f.zip",
        form13f(),
    )
