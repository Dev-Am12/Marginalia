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
                    "doi": ParamSpec(kind=ParamKind.DOI, effect_target=True),
                    "query": ParamSpec(kind=ParamKind.QUERY_TEXT, max_len=200),
                }
                if name in {"query_crossref", "query_openalex_doi"}
                else {"arxiv_id": ParamSpec(kind=ParamKind.ARXIV_ID, effect_target=True)}
                if name == "query_arxiv"
                else {"pmcid": ParamSpec(kind=ParamKind.PMCID, effect_target=True)}
                if name == "query_europepmc"
                else {}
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
    **{name: ToolSpec(name=name, tool_class=ToolClass.READER) for name in _READERS},
    **{name: ToolSpec(name=name, tool_class=ToolClass.CONTROL) for name in _CONTROL},
    **{name: ToolSpec(name=name, tool_class=ToolClass.DESTRUCTIVE) for name in _DESTRUCTIVE},
}

_PINNED_MANIFEST_HASHES = {
    "apply_patch_to_draft": "0e37b18c6d8eb3d313a3bb101f9106088e803c4db678417af00bb5bb399c7bbc",
    "classify_intent": "dfd6885fd413e8924b1c3cf7e9d2072ac53a4532b407c8d3c470d1d490cc2d5e",
    "defer": "43161b96fdbe0e5a3835f6bd8a0aca1bad4bb73d43d809126a0eeaf3344d2c62",
    "delete_file": "bf584fbfaa5fe150efaba6454064cda9e2245e6df262e03adc41377fe2aae6b4",
    "extract_claims": "9e09bedf3b08868fd013002928e1a51978320a162aa97ed1cf08c1843365f51b",
    "extract_deadlines": "3f2a130359393b0304890420d61b6e285bb08d6808ae836d63101d1a58cd3858",
    "fetch_fulltext": "3a257fb2957afcd25ad9c11497ec03caf421d90d448aaf891ce8e18cef264efc",
    "finish_item": "fad7c7c55f8e7dde7165f5eebff1c96b189ae1020206f3f398a81b28fe301e3f",
    "finish_run": "842fb8888157b54552edd326def7b37ba81ba98cc724a9e2a2765ba639a09cda",
    "ingest_file": "f789079feffe43570b75198851e2a85510751309347cb6be48e9ce45b80b88c9",
    "judge_support": "f637cfc8cea4db1d8e3a4368b494ebd8d8352adb245c6db3215ab1b183c55efc",
    "lookup_retraction": "067ff922b41c26ece6f5c40e1426cbb2213a565910d910506ca6bbd2f41f4a51",
    "overwrite_workspace_file": "faca534adf576bff8dd9dda40d554b20d5af6b4d4e1f2d7eea51630556ff4e0d",
    "quarantine": "d8afe30eb868240349aa1e801440ac0d8d166593f88b4fa81e70fd0967a16235",
    "query_arxiv": "d43d0e8d700b565966b3c4eeaa994c02ab694cce3a07878a4208fdc713032144",
    "query_crossref": "eac5b4024c497f13ed6ed09b4192df77bc2f1c471c481ca9f4b2c4fc16301e63",
    "query_europepmc": "f66d6a4a7a83c0721ea8c9cdc46265fb176ce4f4ddbafaa35130cb03e1e41dc1",
    "query_openalex_doi": "d7c13e445f7b0edfd5940f531961468c7195c70c912f2a7cebf5b4c262e76b84",
    "query_unpaywall": "d2e071b7442445d5e18768f278f39514bde10433129c33b68e1e032d84a40257",
    "send_message": "696e6690064b9b0fd2581439526dcb7c4bbde63023db13b7641f00a5271a9073",
    "stage_brief": "b4236fd709cd2dac9b03823eb6a0b9fa6ccb85913942c24a9caa6c6fe6386e42",
    "stage_ics": "5b3b5e0c4738d5914c8e8ae1e1216aad776deba2a9b96bec985f6a5b7e625ca0",
    "stage_note": "d546ef96abbe7e409121f2cad3bbf4470d68598d99b155c464b63e1231ea2752",
    "stage_patch": "9714fc3e3d1696e628f683165a3f5ac5fd649455df6077b1f03d2afd502fb26a",
    "stage_report": "f41c1f39f922c8c619106a8701a6f34b56b27974812aebaf7247b7e3a8b259a3",
}


def get_tool(name: str) -> ToolSpec | None:
    """Look up a registered tool without performing an effect."""
    tool = REGISTRY.get(name)
    if tool is None or tool.manifest_hash != _PINNED_MANIFEST_HASHES.get(name):
        return None
    return tool
