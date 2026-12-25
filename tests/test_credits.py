from ics.core import credits as C


def parse(raw, **kw):
    return C.parse_credits(raw, **kw)


def test_standard_format_and_handle_extraction():
    r = parse("Director: Mingi Kang @aarch.film")[0]
    assert r.status == "ok"
    assert r.text == "Director | Mingi Kang (@aarch.film)"


def test_url_to_handle_and_multiple_people():
    r = parse("Assistant Director - Yeyoung Kim (instagram.com/mimyo_yeye), Seohyun Son")[0]
    assert r.text == "Assistant Director | Yeyoung Kim (@mimyo_yeye), Seohyun Son"


def test_invalid_handle_goes_to_review_and_keeps_raw():
    raw = "Editor | Foo @bad-id!"
    r = parse(raw)[0]
    assert r.status == "review" and r.text == raw


def test_ambiguous_ampersand_is_not_auto_split():
    raw = "Colorist: A & B"
    r = parse(raw)[0]
    assert r.status == "review" and r.text == raw  # 자동 확정 없이 원문 유지
    assert r.candidate_text == "Colorist | A, B"  # 제안만 제공


def test_line_without_delimiter_is_review():
    r = parse("그냥 이름만 있는 줄")[0]
    assert r.status == "review" and r.text == "그냥 이름만 있는 줄"


def test_same_role_lines_are_merged():
    rows = parse("Director: A (@a)\nDirector: B (@b)")
    assert len(rows) == 1 and rows[0].text == "Director | A (@a), B (@b)"


def test_dictionary_unique_match_applies_automatically():
    look = lambda name: [("Seohyun Son", "sh_son")] if name == "Seohyun Son" else []  # noqa: E731
    r = parse("Editor: Seohyun Son", lookup=look)[0]
    assert r.text == "Editor | Seohyun Son (@sh_son)"


def test_dictionary_homonyms_are_never_auto_confirmed():
    look = lambda name: [("Kim Min", "kim_a"), ("Kim Min", "kim_b")]  # noqa: E731
    r = parse("Editor: Kim Min", lookup=look)[0]
    p = r.people[0]
    assert p.handle is None and p.status == "candidates" and sorted(p.candidates) == ["kim_a", "kim_b"]
    assert "@" not in r.text


def test_dictionary_auto_apply_can_be_disabled():
    look = lambda name: [("A", "a_id")]  # noqa: E731
    r = parse("Editor: A", lookup=look, auto_apply_unique=False)[0]
    assert r.people[0].handle is None


def test_headers_and_separators_are_ignored():
    rows = parse("[CREDITS]\n-----\nDirector: A")
    assert len(rows) == 1


def test_rows_to_lines_and_review_count():
    rows = parse("Director: A\nbad line")
    assert C.count_review(rows) == 1
    assert C.rows_to_lines(rows)[0] == "Director | A"


# ---- 실제 크레딧 붙여넣기에서 나온 표기 흔들림 (구분자 모양 문자, 그룹 제목, 소속 괄호) ----


def test_lookalike_l_and_I_are_treated_as_pipe_with_note():
    for raw, text in [
        ("GENERATOR l Foo Bar", "Generator | Foo Bar"),
        ("PRODUCTION SOUND l Foo Bar, Baz Qux", "Production Sound | Foo Bar, Baz Qux"),
        ("MATCH MOVE I 75mm studio", "Match Move | 75mm studio"),
        ("ART-TEAM l Foo Bar", "ART-TEAM | Foo Bar"),  # 'ART' 로 잘못 쪼개지지 않는다
        ("3D VFX l STUDIO ABC", "3D VFX | STUDIO ABC"),
    ]:
        r = parse(raw)[0]
        assert r.status == "ok" and r.text == text, (raw, r.text, r.reasons)
        assert any("구분자" in x for x in r.reasons)  # 해석했다는 사실을 비고에 남긴다


def test_pipe_lookalike_characters_are_always_pipes():
    r = parse("LOCATION TEAMㅣGRAY LOCATION")[0]
    assert r.status == "ok" and r.text == "Location Team | GRAY LOCATION"
    assert parse("PRODUCTION DESIGN｜Mu:E")[0].text == "Production Design | Mu:E"
    assert parse("PRODUCTION DESIGN l Mu:E")[0].text == "Production Design | Mu:E"  # 뒤의 ':' 보다 앞의 'l' 이 구분자


def test_lookalike_does_not_swallow_normal_text():
    r = parse("Thanks I love you all")[0]  # 대명사 I: 역할처럼 보이지 않으므로 그대로 검토 대상
    assert r.status == "review" and r.text == "Thanks I love you all"
    r = parse("Director | Foo I Bar")[0]  # 이미 '|' 가 있으면 건드리지 않는다
    assert r.text == "Director | Foo I Bar"


def test_group_header_is_not_an_error_and_groups_do_not_merge():
    raw = (
        "LIGHTING CREW (DAY 1)\n1st | A One\n2nd | B Two\n\n"
        "LIGHTING CREW (DAY 2,3)\n1st |  C Three\n2nd | B Two, D Four\n"
    )
    rows = parse(raw)
    assert [r.status for r in rows] == ["ok"] * 6 and not C.count_review(rows)
    assert [r.text for r in rows] == [
        "LIGHTING CREW (DAY 1)",
        "1st | A One",
        "2nd | B Two",
        "LIGHTING CREW (DAY 2,3)",
        "1st | C Three",
        "2nd | B Two, D Four",
    ]
    assert "그룹 제목" in rows[0].reasons[0]


def test_line_without_delimiter_before_non_ordinal_line_is_still_review():
    rows = parse("Director | A\nSOME TITLE\nEditor | B")  # 역할 줄 사이의 구분자 없는 줄은 추측하지 않는다
    assert [r.status for r in rows] == ["ok", "review", "ok"]


def test_leading_title_line_before_the_first_role_is_kept_as_plain_text():
    rows = parse("SOME TITLE\nDirector | A")
    assert rows[0].status == "ok" and rows[0].text == "SOME TITLE" and rows[1].status == "ok"


def test_same_role_is_merged_only_inside_a_block():
    rows = parse("VFX Supervisor | A\nVFX SUPERVISOR | B\n\nVFX Supervisor | C")
    assert [r.text for r in rows] == ["VFX Supervisor | A, B", "VFX Supervisor | C"]  # 빈 줄 너머는 소속이 다를 수 있다


def test_affiliation_parentheses_are_preserved():
    assert parse("Edit | YVNG WING (IDIOTS), NOHP (IDIOTS)")[0].text == "Edit | YVNG WING (IDIOTS), NOHP (IDIOTS)"
    assert parse("Director | Foo (Mu:E) @foo_id")[0].text == "Director | Foo (Mu:E) (@foo_id)"
    r = parse("ART DIRECTOR | Jinsil & Bona (Mu:E)")[0]
    assert r.status == "review" and r.candidate_text == "Art Director | Jinsil, Bona (Mu:E)"
    assert parse("Editor | Foo (@foo_id)")[0].text == "Editor | Foo (@foo_id)"  # 핸들 괄호는 기존처럼
    assert parse("Editor | Foo (broken")[0].text == "Editor | Foo broken"  # 짝이 안 맞는 괄호만 제거


def test_similar_domain_does_not_create_instagram_handle():
    row = parse("Director | A https://notinstagram.com/someone")[0]
    assert all(p.handle is None for p in row.people)


def test_ampersand_with_only_one_handle_remains_review():
    raw = "Production | A & B (@studio)"
    row = parse(raw)[0]
    assert row.status == "review" and row.text == raw


def test_title_lines_wrapped_names_and_copyright_are_not_errors():
    raw = (
        "LNGSHOT- “Bananas” MV\\nDirected by AISULTAN\\n\\n"
        "Production Assistant | JIHYO KIM, TAEIN JUNG,\\nSANGCHUN PARK, DONGYURK YEOM\\n"
        "Runner | SAN HUH\\n\\n(C) 2026 MOREVISION ENTERTAINMENT. All rights reserved.\\n"
    ).replace("\\n", "\n")
    rows = parse(raw)
    assert C.count_review(rows) == 0
    assert rows[0].text == "LNGSHOT- “Bananas” MV" and rows[1].text == "Directed by AISULTAN"
    pa = next(r for r in rows if r.role == "Production Assistant")
    assert [p.name for p in pa.people] == ["JIHYO KIM", "TAEIN JUNG", "SANGCHUN PARK", "DONGYURK YEOM"]
    assert rows[-1].text.startswith("(C) 2026") and rows[-1].status == "ok"


def test_unknown_line_between_roles_still_needs_review():
    rows = parse("Director | A B\nsome stray words here\nEditor | C D")
    assert [r.status for r in rows] == ["ok", "review", "ok"]


def test_role_and_is_unified_to_ampersand_with_spaces():
    for raw, role in (
        ("Beauty and Cleanup Supervisor | A B", "Beauty & Cleanup Supervisor"),
        ("Beauty & Cleanup Studio | DIAP", "Beauty & Cleanup Studio"),
        ("Hair&Make up for Casting | JISOO CHOI", "Hair & Make Up for Casting"),
        ("R&D | A B", "R&D"),
    ):
        r = parse(raw)[0]
        assert r.status == "ok" and r.role == role and r.text.startswith(role + " | "), raw
    # 이름 쪽의 and/& 는 바꾸지 않는다
    assert parse("Studio | Smith and Sons")[0].people[0].name in ("Smith and Sons", "Smith")


# ---- 묶음 구분 줄('_')과 묶음 제목 (실제 크레딧: TONE AEND MANOR 제작 MV) ----
REAL_UNDERSCORE = """Director | KIM HYUNSOO @hyunxu_1ll7
1st Assistant Director | LEE JUEHYUNG, JEONG JAEHOON
2nd Assistant Director | LEE YESEUL
Production | TONE AEND MANOR @toneaendmanor
_
Director of Photography | SEO GIUNG [Line of Sight] @seogiung_dp
Focus Puller | LEE SEUNG JONG
2nd | CHA JUN SUNG
DIT | YANG HYUK JAE
3rd | LEE DO HOON
_
Gaffer | PARK BYUNGJU @b.think_light
Lighting Assistant | JEONG WOOHYEONG, CHOI HOJUN, HAM JEONG PYO, LEE GYUNGMAN, EUN SEUNGSU, SON JIWON
_
PRODUCTION DESIGN | RAMI
Art director | JIWON KIM
Art team | HYUNJOON SHIM, YUJEONG LEE, SEULGI LEE
_
Production Assistant | YANG MIN GEOL @realize_erik
Crew | YUN DAEYOUNG, OH GWANGMIN
_
Post Production
Producer | KIM HYUNSOO
Edit | KIM HYUNSOO
_
D.I | CAPRA @capra.official.colour
_
Beauty & Cleanup Artist / Lead | JUNG YEON JAE @xxeonzae [UNSURFACEWORKS]
Beauty | DIAP @digital_apgujeong
Cleanup | ROTOVERSE STUDIO @rotoversestudio
"""


def test_underscore_spacers_and_group_titles_need_no_review():
    rows = parse(REAL_UNDERSCORE)
    assert C.count_review(rows) == 0
    lines = C.rows_to_lines(rows)
    assert lines.count("_") == 7  # 묶음 구분 줄은 그대로 (인스타그램은 빈 줄을 지운다)
    assert "Post Production" in lines  # '_' 다음, 역할 줄 앞의 짧은 줄은 묶음 제목
    assert "Art Team | HYUNJOON SHIM, YUJEONG LEE, SEULGI LEE" in lines  # 역할 대소문자를 사전 역할과 맞춤
    assert "Production Design | RAMI" in lines and "D.I | CAPRA (@capra.official.colour)" in lines
    assert "Beauty & Cleanup Artist / Lead | JUNG YEON JAE [UNSURFACEWORKS] (@xxeonzae)" in lines
    assert lines[0] == "Director | KIM HYUNSOO (@hyunxu_1ll7)" and lines[-1].startswith("Cleanup | ROTOVERSE")
    # 같은 역할이라도 '_' 로 나뉜 묶음끼리는 합치지 않는다
    assert lines.count("Producer | KIM HYUNSOO") == 1 and "Edit | KIM HYUNSOO" in lines


def test_spacer_lines_are_not_doubled_or_left_at_the_edges():
    rows = parse("_\nDirector | A\n_\n.\nEditor | B\n_")
    assert C.rows_to_lines(rows) == ["Director | A", "_", "Editor | B"]


def test_caption_and_comments_do_not_start_or_end_with_a_spacer():
    from ics.core.caption import split_caption

    lines = C.rows_to_lines(parse(REAL_UNDERSCORE))
    res = split_caption("본문", lines, limit=300)
    assert res.comments
    for part in [res.caption, *res.comments]:
        rows = part.split("\n")
        assert rows[0].strip() != "_" and rows[-1].strip() != "_"


def test_role_case_ids_and_optional_upper_names():
    rows = parse("PRODUCTION DESIGN | Rami @RamiArt\nDIT | yang hyuk jae\nvfx supervisor | A\nD.I | CAPRA\n2nd AD | B")
    lines = C.rows_to_lines(rows)
    assert lines == [
        "Production Design | Rami (@ramiart)",
        "DIT | yang hyuk jae",
        "VFX Supervisor | A",
        "D.I | CAPRA",
        "2nd AD | B",
    ]
    C.upper_names(rows)
    assert C.rows_to_lines(rows)[:2] == ["Production Design | RAMI (@ramiart)", "DIT | YANG HYUK JAE"]
