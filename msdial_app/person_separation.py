"""Campaign scope only. This decision neither classifies Catalog data nor decides acquisition."""

FIELD = "person_decided_separation_request"
IC = "IC_Anion exchage mode"
UNITS = (
    ("mb_post", "MPST000018", "b9f144cfdf2419dbae9d"),
    ("mb_post", "MPST000034", "b1e9a2bfc26e61798eb9"),
    ("mb_post", "MPST000059", "83c5be7236f422433f10"),
    ("mb_post", "MPST000067", "f33e6fa116f5aa3019fb"),
    ("mb_post", "MPST000075", "437207cde315a101ba12"),
    ("mb_post", "MPST000086", "36bec184dc3334606db6"),
    ("mb_post", "MPST000106", "86decdef9ce9612cae8b"),
    ("mb_post", "MPST000111", "3d3da38733921f3fd9c6"),
)


def binding(unit):
    identity = tuple(unit.get(k) for k in ("repository", "accession", "unit_id"))
    if (identity not in UNITS or unit.get("separation") != "Unknown"
            or unit.get("chromatography") != IC or unit.get("acquisition_mode") != "Unknown"):
        return {}
    return {FIELD: {
        "repository": identity[0], "accession": identity[1], "unit_id": identity[2],
        "source_separation": "Unknown", "chromatography": IC, "campaign_separation": "LC-MS",
        "author": "Hiroshi Tsugawa", "author_role": "campaign author",
        "author_attribution": "Campaign author identified from project context; decision text quoted from supplied brief.",
        "channel": "conversation", "date": "2026-12-20",
        "source": "2026-12-20-e1-ic-ms-as-lc.md",
        "question": ("MB-POST has 8 IC-MS units (ion chromatography coupled to a Q Exactive, 8 studies). "
                     "Treat them as LC and include them in the campaign, or leave them out of scope?"),
        "answer": "はい、いれます。とても重要なデータだと思っています。",
    }}
