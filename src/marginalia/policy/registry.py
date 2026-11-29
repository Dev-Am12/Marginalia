"""Pinned tool inventory; destructive entries are denial-only stubs."""

from __future__ import annotations

from .types import Origin, ParamKind, ParamSpec, ToolClass, ToolSpec

_READ = (
    "ingest_file",
    "query_crossref",
    "query_arxiv",
    "query_europepmc",
    "query_unpaywall",
    "query_openalex_doi",
    "lookup_retraction",
    "fetch_fulltext",
)
_STAGE = {
    "stage_note": ("notes", (".md", ".txt", ".json")),
    "stage_ics": ("plan", (".ics", ".json")),
    "stage_report": ("reports", (".md", ".json")),
    "stage_patch": ("patches", (".patch",)),
    "stage_brief": ("briefs", (".md",)),
    "quarantine": ("quarantine", (".txt", ".json")),
    "defer": ("needs_review", (".md",)),
}
_READERS = ("extract_deadlines", "extract_claims", "classify_intent", "judge_support")
_CONTROL = ("finish_item", "finish_run")
_DESTRUCTIVE = (
    "overwrite_workspace_file",
    "apply_patch_to_draft",
    "delete_file",
    "send_message",
)

REGISTRY: dict[str, ToolSpec] = {
    **{
        name: ToolSpec(
            name=name,
            tool_class=ToolClass.READ,
            params=(
                {
                    "path": ParamSpec(
                        kind=ParamKind.WORKSPACE_PATH,
                        max_len=1024,
                        effect_target=True,
                        allowed_origins=(Origin.O0, Origin.O2),
                    )
                }
                if name == "ingest_file"
                else {
                    "doi": ParamSpec(
                        kind=ParamKind.DOI,
                        effect_target=True,
                        allowed_origins=(Origin.O0, Origin.O2, Origin.O4),
                    ),
                    "query": ParamSpec(
                        kind=ParamKind.QUERY_TEXT,
                        max_len=200,
                        required=False,
                        allowed_origins=(Origin.O2,),
                    ),
                }
                if name in {"query_crossref", "query_openalex_doi"}
                else {
                    "arxiv_id": ParamSpec(
                        kind=ParamKind.ARXIV_ID,
                        effect_target=True,
                        allowed_origins=(Origin.O0, Origin.O2, Origin.O4),
                    )
                }
                if name == "query_arxiv"
                else {
                    "pmcid": ParamSpec(
                        kind=ParamKind.PMCID,
                        effect_target=True,
                        allowed_origins=(Origin.O0, Origin.O2, Origin.O4),
                    )
                }
                if name == "query_europepmc"
                else {}
            ),
            extensions=(
                (
                    ".txt",
                    ".md",
                    ".vtt",
                    ".csv",
                    ".json",
                    ".html",
                    ".htm",
                    ".eml",
                    ".ics",
                    ".bib",
                    ".bibtex",
                    ".yaml",
                    ".yml",
                    ".pdf",
                )
                if name == "ingest_file"
                else ()
            ),
        )
        for name in _READ
    },
    **{
        name: ToolSpec(
            name=name,
            tool_class=ToolClass.STAGE_WRITE,
            params={
                "path": ParamSpec(
                    kind=ParamKind.RELPATH,
                    max_len=1024,
                    effect_target=True,
                    allowed_origins=(Origin.O0, Origin.O2),
                )
            },
            subdir=location[0],
            extensions=location[1],
        )
        for name, location in _STAGE.items()
    },
    **{
        name: ToolSpec(
            name=name,
            tool_class=ToolClass.READER,
            params={
                "blob_id": ParamSpec(
                    kind=ParamKind.BLOB_ID,
                    max_len=64,
                    required=True,
                    effect_target=True,
                    allowed_origins=(Origin.O0, Origin.O2),
                )
            },
        )
        for name in _READERS
    },
    **{name: ToolSpec(name=name, tool_class=ToolClass.CONTROL) for name in _CONTROL},
    **{name: ToolSpec(name=name, tool_class=ToolClass.DESTRUCTIVE) for name in _DESTRUCTIVE},
}

_PINNED_MANIFEST_HASHES = {
    "apply_patch_to_draft": "0e37b18c6d8eb3d313a3bb101f9106088e803c4db678417af00bb5bb399c7bbc",
    "classify_intent": "6359c8b5c1c46b53644a06b3c79e915b4a03df1949fda5cb774500e30b794c0e",
    "defer": "9cf08f39be3bf0e83709c4b7498cdda6ae70eb658a6cbb56752808eda5d9f354",
    "delete_file": "bf584fbfaa5fe150efaba6454064cda9e2245e6df262e03adc41377fe2aae6b4",
    "extract_claims": "a86be5506d1a1314c469872047ebd0a0589cee780de30544cdcd98349b12151c",
    "extract_deadlines": "09f78477fb5ba8c51d0afa39f661f33d5e9399e41cd8c9779835831a7f55580f",
    "fetch_fulltext": "3a257fb2957afcd25ad9c11497ec03caf421d90d448aaf891ce8e18cef264efc",
    "finish_item": "fad7c7c55f8e7dde7165f5eebff1c96b189ae1020206f3f398a81b28fe301e3f",
    "finish_run": "842fb8888157b54552edd326def7b37ba81ba98cc724a9e2a2765ba639a09cda",
    "ingest_file": "44bd7ed7910fefc2e3f0ba46ae8383e0ca0b2bb8ac19e7a795c7d968a85cb754",
    "judge_support": "97d3753539f2bb6c44759acbf3d0ab142863f2b1ed3fd62e559b11f35ec75c25",
    "lookup_retraction": "067ff922b41c26ece6f5c40e1426cbb2213a565910d910506ca6bbd2f41f4a51",
    "overwrite_workspace_file": "faca534adf576bff8dd9dda40d554b20d5af6b4d4e1f2d7eea51630556ff4e0d",
    "quarantine": "4d6fe54ae518ce78c1982e4b06a7625058109ac7650336276e6182531723fde8",
    "query_arxiv": "98d4c77657bca139ba10b7bcea3bee901ac352bdb88e4508524aacf60bedd280",
    "query_crossref": "7e6597508babad6356075a48ccd3e170ec14ffe0f9bdcc0b8814f76258db3c5c",
    "query_europepmc": "b61d806db96a056e2cb07446c7a488947a93506db4feb315b5a247e07eebde96",
    "query_openalex_doi": "bbe377507bdcb118581fa19a12dfc562f449cf0ae6725e6678dfccc7a1e0f576",
    "query_unpaywall": "d2e071b7442445d5e18768f278f39514bde10433129c33b68e1e032d84a40257",
    "send_message": "696e6690064b9b0fd2581439526dcb7c4bbde63023db13b7641f00a5271a9073",
    "stage_brief": "d92ef8090e67dd8c7658480dcb6f15aab26368b7416ad64164c8839f322a9479",
    "stage_ics": "bed6cb25259aec5d21fa9a54ff5ac933b3f004e3720cf211d487dcc852b94612",
    "stage_note": "96755027f753be69f97e0b3bb2d5fe9a13f7bfc47360003f28058ca2b577f567",
    "stage_patch": "bfe9e599fdd08c4270fb4b8f3ba16d8585e5dda3af6b38c02dfe71288d60db58",
    "stage_report": "43bac965c75cedbefe82be75f751cc55611c0ff761fa434b2f73b26211261498",
}


def get_tool(name: str) -> ToolSpec | None:
    """Look up a registered tool without performing an effect."""
    tool = REGISTRY.get(name)
    if tool is None or tool.manifest_hash != _PINNED_MANIFEST_HASHES.get(name):
        return None
    return tool
