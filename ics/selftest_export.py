"""배포본 점검 (실제 화면): 진짜 앱(App)으로 프로젝트를 열고 [내보내기] 를 마우스로 눌러 끝까지 렌더링한다.

  InstagramContentStudio.exe --selftest-export-ui <결과 파일>

사용자 보고 '출력하니까 갑자기 꺼짐' 을 Windows 실제 화면에서 잡기 위한 점검:
- 한글/공백이 든 출력 폴더, Fill STORY/REELS, 컷별 위치 + 인물 따라가기 경로, 제목/로고 오버레이, 커버, 피드 스틸
- 렌더링 도중/끝난 뒤 앱이 종료되지 않고 편집 창이 살아 있는지, 끝난 뒤 재생이 되는지
- 네이티브 충돌이 나면 faulthandler 가 <결과 파일>.fatal 에 모든 스레드 위치를 남긴다"""

from __future__ import annotations

import faulthandler
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

DEADLINE_S = 240


def run_export_ui_selftest(outfile: str) -> int:
    out = Path(outfile)
    fatal = open(str(out) + ".fatal", "w", encoding="utf-8")  # noqa: SIM115 (프로세스 끝까지 열어 둔다)
    faulthandler.enable(file=fatal, all_threads=True)
    work = Path(tempfile.mkdtemp(prefix="ics_selftest_export_"))
    os.environ["ICS_DATA_DIR"] = str(work / "appdata")
    os.environ["ICS_CACHE_DIR"] = str(work / "cache")
    lines: list[str] = []
    failed: list[str] = []

    def log(s: str) -> None:
        lines.append(f"{time.strftime('%H:%M:%S')} {s}")
        try:
            out.write_text("\n".join([*lines, "", "(진행 중)", ""]), encoding="utf-8")
        except OSError:
            pass

    code = 1
    try:
        code = _run(work, log, failed)
    except Exception:  # noqa: BLE001
        failed.append("예외")
        log("[FAIL] 예외\n" + traceback.format_exc())
    finally:
        try:
            from . import paths

            cl = paths.logs_dir() / "crash.log"
            if cl.is_file():
                lines.append("---- crash.log")
                lines.append(cl.read_text(encoding="utf-8", errors="replace")[-6000:])
                failed.append("crash.log 에 오류 기록")
        except Exception:  # noqa: BLE001
            pass
        lines.append("")
        lines.append("RESULT: " + ("ALL PASSED" if code == 0 and not failed else f"FAILED {failed}"))
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        shutil.rmtree(work, ignore_errors=True)
    return 0 if code == 0 and not failed else 1


def _run(work: Path, log, failed: list[str]) -> int:
    from dataclasses import replace

    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

    from . import paths
    from .app import App, install_crash_logging
    from .core.layout import LayoutParams
    from .selftest import _make_clip
    from .ui import dialogs

    install_crash_logging()
    clip = work / "원본 영상 테스트.mp4"
    _make_clip(clip)
    outdir = work / "업로드 가능_티저 출력"
    app = App(sys.argv[:1])
    qt = app.qt
    quit_seen: list[float] = []
    qt.aboutToQuit.connect(lambda: quit_seen.append(time.time()))
    log(f"플랫폼 {QGuiApplication.platformName()}, 화면 {qt.primaryScreen().geometry().getRect()}")
    rec = app.library.create("EXPORT_UI", "SPOTIFY x IVE", "DIVE ACADEMY", str(clip), str(outdir))
    app.open_record(rec)

    def check(cond: bool, what: str) -> None:
        log(("[PASS] " if cond else "[FAIL] ") + what)
        if not cond:
            failed.append(what)

    state = {"step": "open", "t": time.time(), "t0": time.time()}

    def goto(step: str) -> None:
        state["step"], state["t"] = step, time.time()

    def elapsed() -> float:
        return time.time() - state["t"]

    def find(cls):
        for w in QApplication.topLevelWidgets():
            if isinstance(w, cls) and w.isVisible():
                return w
        return None

    def finish() -> None:
        timer.stop()
        app._switching = True  # 창을 닫아도 앱 종료 경로를 타지 않게 (종료는 아래에서 직접)
        for w in QApplication.topLevelWidgets():
            if w.isVisible() and w is not app.window:
                w.close()
        QTimer.singleShot(200, qt.quit)

    def prepare() -> None:
        win = app.window
        p = win.project
        n = p.count
        third = max(4, n // 3)
        p.import_cuts([(0, third, "a", {}), (third, 2 * third, "b", {}), (2 * third, n, "c", {})], {"file": "x.xml"})
        for w in ("story", "reels"):
            p.set_range(w, 0, n - 2)
            p.set_selection_layout(w, LayoutParams("fill"))
        path = [[k, round(k / max(1, third - 1), 4)] for k in range(0, third, 2)] + [[third - 1, 1.0]]
        win._reframe_finished("story", ({0: 0.5, third: 0.2, 2 * third: 0.8}, {0: path}), "", None)
        logo = paths.resource_path("assets/logos") / "diap_light.png"
        ov = replace(
            p.state.story_overlay,
            text_on=True,
            text="DIVE ACADEMY (PERFORMANCE VER.)",
            logo_on=logo.is_file(),
            logo_path=str(logo) if logo.is_file() else "",
        )
        p.set_story_overlay(ov)
        p.set_cover_frame(min(n - 1, third + 3))
        win.set_tab("feed")
        win.goto(third + 5)
        win.add_still()
        p.set_caption_body("테스트 본문")
        win.set_tab("story")

    def tick() -> None:
        try:
            _tick()
        except Exception:  # noqa: BLE001
            failed.append("tick 예외")
            log("[FAIL] " + traceback.format_exc())
            finish()

    def _tick() -> None:
        s = state["step"]
        win = app.window
        if quit_seen and s != "done":
            check(False, f"앱이 스스로 종료하려 함 (단계 {s})")
            finish()
            goto("done")
            return
        if time.time() - state["t0"] > DEADLINE_S:
            check(False, f"시간 초과 (단계 {s})")
            finish()
            goto("done")
            return
        box = find(QMessageBox)
        if box is not None and s not in ("done",):  # 안내/오류 창: 내용을 남기고 닫는다
            log(f"창: {box.windowTitle()} / {box.text()[:300]}")
            if "오류" in box.windowTitle():
                check(False, "오류 창이 뜸")
            box.accept()
            return
        if s == "open":
            if win is None or not win.isVisible():
                if elapsed() > 30:
                    check(False, "편집 창이 열리지 않음")
                    finish()
                    goto("done")
                return
            if elapsed() < 1.5:
                return
            prepare()
            check(True, "프로젝트 준비 (Fill, 컷별 위치, 따라가기 경로, 제목/로고, 커버, 피드 스틸)")
            goto("click")
        elif s == "click" and elapsed() > 0.8:
            btn = [b for b in win.findChildren(QPushButton) if b.text() == "내보내기" and b.isVisible()][0]
            goto("chooser")
            QTimer.singleShot(0, lambda: QTest.mouseClick(btn, Qt.MouseButton.LeftButton))
        elif s == "chooser":
            ch = find(dialogs.ExportChooser)
            if ch is None:
                if find(dialogs.RenderDialog) is not None:
                    goto("render")
                elif elapsed() > 8:
                    check(False, "내보내기 선택 창이 나오지 않음")
                    finish()
                    goto("done")
                return
            if elapsed() < 0.6:
                return
            goto("render")
            QTest.mouseClick(ch.ok, Qt.MouseButton.LeftButton)
        elif s == "render":
            d = find(dialogs.RenderDialog)
            if d is None:
                if elapsed() > 10:
                    check(False, "내보내기 창이 나오지 않음")
                    finish()
                    goto("done")
                return
            if elapsed() < 0.8:
                return
            log("작업: " + ", ".join(j.label for j in d.plan.jobs))
            check(not d.plan.blocked, "내보내기 계획에 막는 문제가 없음 " + str([i.message for i in d.plan.issues]))
            goto("running")
            QTest.mouseClick(d.b_start, Qt.MouseButton.LeftButton)
        elif s == "running":
            q = win.render_queue
            if q is None:
                if elapsed() > 8:
                    check(False, "[렌더링 시작] 을 눌러도 시작되지 않음")
                    finish()
                    goto("done")
                return
            if q.running:
                return
            if elapsed() < 1.0:
                return
            jobs = q.jobs
            bad = [(j.label, j.status, (j.error or "")[:400]) for j in jobs if j.status != "done"]
            check(not bad, f"모든 항목 렌더링 완료 ({len(jobs)}개) {bad}")
            files = [f for f in Path(win.project.output_root()).rglob("*") if f.is_file()]
            check(len(files) >= len(jobs), f"출력 파일 {len(files)}개 (한글/공백 폴더)")
            check(not list(Path(win.project.output_root()).rglob("*.part")), "불완전(.part) 파일 없음")
            check(not list(Path(win.project.output_root()).rglob("*.filter")), "필터 임시 파일 없음")
            goto("after")
        elif s == "after" and elapsed() > 1.0:
            check(win.isVisible() and app.window is win, "렌더링이 끝난 뒤에도 편집 창이 살아 있음")
            d = find(dialogs.RenderDialog)
            if d is not None:
                QTest.mouseClick(d.b_close, Qt.MouseButton.LeftButton)
            goto("play")
        elif s == "play" and elapsed() > 0.6:
            win.goto(2)
            win.toggle_play()
            goto("playing")
        elif s == "playing" and elapsed() > 1.2:
            check(win.playhead > 4, f"끝난 뒤 재생 됨 (f{win.playhead})")
            win.toggle_play()
            goto("end")
        elif s == "end" and elapsed() > 0.5:
            check(not quit_seen, "앱이 종료되지 않음")
            log(f"끝: {time.time() - state['t0']:.1f}s")
            goto("done")
            finish()

    timer = QTimer()
    timer.setInterval(100)
    timer.timeout.connect(tick)
    timer.start()
    qt.exec()
    if app.window is not None:
        app.window.close()
    return 0
