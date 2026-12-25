"""앱 진입점: 프로젝트 목록 -> (분석/재연결) -> 편집 창."""

from __future__ import annotations

import os
import sys
import traceback

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from . import APP_NAME, paths
from .core import ffbin
from .core.frameindex import build_frame_index
from .core.iddict import IdDictionary
from .core.media import analyze
from .core.project import Project
from .core.store import Library, ProjectRecord
from .ui import theme
from .ui.dialogs import MediaReportDialog, NewProjectDialog, ProjectListDialog
from .ui.loading import LoadingDialog, run_in_thread
from .ui.main_window import EditorWindow
from .ui.settings import Settings
from .ui.update_ui import AutoUpdate, report_last_update
from .ui.widgets import studio_icon


class App:
    def __init__(self, argv=None):
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        self.qt = QApplication.instance() or QApplication(argv or sys.argv)
        # 편집 창 <-> 프로젝트 목록 전환 중에는 열린 창이 잠시 없다. 기본값(True)이면 그 순간 앱이 통째로 종료되므로
        # 자동 종료를 끄고, 사용자가 편집 창을 닫거나 프로젝트 목록을 취소할 때만 명시적으로 종료한다.
        self.qt.setQuitOnLastWindowClosed(False)
        self._switching = False
        self.qt.setApplicationName(APP_NAME)
        theme.apply(self.qt)
        self.qt.setWindowIcon(studio_icon())
        self.settings = Settings()
        self.library = Library()
        self.iddict = IdDictionary()
        self.window: EditorWindow | None = None
        sys.excepthook = self._excepthook

    def _excepthook(self, et, ev, tb):
        text = "".join(traceback.format_exception(et, ev, tb))
        try:
            (paths.logs_dir() / "crash.log").open("a", encoding="utf-8").write(text + "\n")
        except OSError:
            pass
        QMessageBox.critical(
            None,
            "예기치 못한 오류",
            f"오류가 발생했습니다. 편집 내용은 자동저장되어 있습니다.\n\n{ev}\n\n(진단 로그: {paths.logs_dir()})",
        )

    # -------------------------------------------------------------- 흐름
    def run(self) -> int:
        try:
            ffbin.ffmpeg(), ffbin.ffprobe()
        except ffbin.FFmpegNotFound as e:
            QMessageBox.critical(None, "FFmpeg 없음", str(e))
            return 2
        QTimer.singleShot(0, self.show_projects)
        QTimer.singleShot(1200, report_last_update)  # 지난 업데이트가 성공/실패했는지 한 번 알려 준다
        self._auto_update = AutoUpdate(self.settings)
        QTimer.singleShot(3000, self._auto_update.start)
        code = self.qt.exec()
        self.cleanup()
        return code

    def cleanup(self) -> None:
        """닫을 때 쓸모없어진 캐시/임시 파일 정리 (실패해도 종료는 그대로)."""
        try:
            from .cleanup import clean_all

            clean_all(self.library, getattr(self, "_current_id", None))
        except Exception:  # noqa: BLE001
            pass

    def _quit(self) -> None:
        self.qt.quit()

    def show_projects(self) -> None:
        if self.window is not None:
            return
        self._switching = False
        dlg = ProjectListDialog(self.library)
        if not dlg.exec():
            self._quit()
            return
        if dlg.new_requested:
            self.new_project()
        elif dlg.chosen:
            self.open_record(dlg.chosen)
        else:
            self._quit()

    def new_project(self) -> None:
        dlg = NewProjectDialog(None, self.settings.get("last_output", ""))
        if not dlg.exec():
            QTimer.singleShot(0, self.show_projects)
            return
        v = dlg.values()
        self.settings.set("last_output", v["output_dir"])
        rec = self.library.create(v["name"], v["artist"], v["title"], v["master_path"], v["output_dir"])
        if dlg.info and (dlg.info.warnings or dlg.info.color_assumed):
            MediaReportDialog(dlg.info).exec()
        self.open_record(rec)

    def open_record(self, rec: ProjectRecord, replaced: bool = False) -> None:
        self._current_id = rec.id
        # 원본 연결 확인 / 재연결
        while not os.path.isfile(rec.master_path):
            m = QMessageBox.question(
                self.window,
                "마스터링 파일을 찾을 수 없음",
                f"원본 파일이 이동되었거나 연결이 끊겼습니다.\n{rec.master_path}\n\n새 위치를 지정할까요?\n"
                "(NAS/외장 디스크라면 연결 상태를 먼저 확인하세요)",
            )
            if m != QMessageBox.StandardButton.Yes:
                QTimer.singleShot(0, self.show_projects)
                return
            p, _ = QFileDialog.getOpenFileName(
                None, "마스터링 영상 다시 연결", "", "영상 (*.mp4 *.mov *.m4v);;모든 파일 (*)"
            )
            if p:
                rec.master_path = p
                self.library.upsert(rec)
        prog = LoadingDialog("프로젝트 여는 중")
        prog.show()
        prog.set_step("영상 분석 중")
        try:
            info = run_in_thread(analyze, rec.master_path)
            if info.errors:
                prog.close()
                MediaReportDialog(info).exec()
                QTimer.singleShot(0, self.show_projects)
                return
            cache = paths.cache_dir(rec.id)
            prog.set_step("프레임 인덱스 구성 중")
            index = run_in_thread(build_frame_index, info, cache, prog.set_step_later)
        except Exception as e:  # noqa: BLE001
            prog.close()
            QMessageBox.critical(None, "영상 분석 실패", f"파일을 읽을 수 없습니다.\n{e}")
            QTimer.singleShot(0, self.show_projects)
            return
        prog.set_step("프로젝트 불러오는 중")
        try:
            project = Project(rec, self.library)
        except RuntimeError as err:
            prog.close()
            QMessageBox.warning(None, "프로젝트 열기 실패", str(err))
            QTimer.singleShot(0, self.show_projects)
            return
        res = project.open()
        project.attach_media(info, index)
        fresh = not project.state.defaults_applied
        project.apply_default_ranges()  # 새 프로젝트: STORY/REELS 를 60초로 미리 지정 (기존 프로젝트는 그대로)
        if fresh:
            from .overlay_presets import LogoPresets

            lp = LogoPresets(self.settings)
            builtin = next((p for p in lp.all() if p.builtin), None)
            if builtin is not None:
                project.apply_default_story_overlay(lp.materialize(builtin))
        # 원본이 바뀐 경우(크기/수정시간/길이) 경고
        summ = None
        if res["restored"]:
            snap, _ = project.store.load_latest()
            summ = (snap or {}).get("media_summary")
        prog.set_step("편집 화면 준비 중")
        win = EditorWindow(project, self.settings, self.iddict, cache, progress=prog.pulse)
        self.window = win
        win.requestProjects.connect(self._back_to_projects)
        win.requestReopen.connect(self._reopen_after_master_change)
        win.closed.connect(self._on_window_closed)
        win.show()
        self.qt.processEvents()
        prog.close()
        msgs = []
        if res["crashed"] and res["restored"]:
            msgs.append("이전 세션이 비정상 종료되어 마지막으로 정상 저장된 상태를 복구했습니다.")
        if res.get("db_recovered") == "backup":
            msgs.append(
                "프로젝트 저장 파일(DB)이 손상되어 별도 백업에서 복구했습니다. 손상된 파일은 프로젝트 폴더에 "
                "'.corrupt_날짜' 이름으로 보관했습니다. 마지막 편집 내용을 확인하세요."
            )
        elif res.get("db_recovered") == "empty":
            msgs.append(
                "프로젝트 저장 파일(DB)이 손상되었고 복구할 백업도 없어 빈 상태로 시작합니다. "
                "손상된 파일은 프로젝트 폴더에 '.corrupt_날짜' 이름으로 보관했습니다."
            )
        if res["skipped"] and res.get("db_recovered") is None:
            msgs.append(f"손상된 저장본 {res['skipped']}개를 건너뛰고 이전 정상 저장본으로 복구했습니다.")
        if (
            summ
            and not replaced  # 마스터를 직접 바꾼 경우는 바꾸기 전에 차이를 이미 보여 줬다
            and (
                abs(summ.get("duration", 0) - info.duration) > 0.05
                or summ.get("w") != info.width
                or summ.get("fps") != info.fps
            )
        ):
            msgs.append("마스터링 파일이 이전과 다릅니다 (길이/해상도/FPS). 컷·구간 위치를 확인하세요.")
        for w in info.warnings:
            msgs.append(w.message)
        if msgs:
            QTimer.singleShot(400, lambda: QMessageBox.information(win, "프로젝트 열기", "\n\n".join(msgs)))

    def _on_window_closed(self) -> None:
        if not self._switching:  # 사용자가 편집 창을 직접 닫음 -> 프로그램 종료
            self._quit()

    def _back_to_projects(self) -> None:
        w = self.window
        if w is None:
            return
        self._switching = True
        if not w.close():  # 렌더링 중 '취소하고 종료' 를 거절한 경우 등: 그대로 편집을 계속한다
            self._switching = False
            return
        self.window = None
        w.deleteLater()
        QTimer.singleShot(0, self.show_projects)

    def _reopen_after_master_change(self) -> None:
        """마스터링 영상 교체: 저장하고 닫은 뒤, 원본 기준 분석 결과(인물 검출)를 지우고 새 영상으로 다시 연다."""
        w = self.window
        if w is None:
            return
        rec = w.project.rec
        self._switching = True
        if not w.close():
            self._switching = False
            return
        self.window = None
        w.deleteLater()
        try:  # 인물 검출 결과는 원본 화면 좌표라 새 영상에 맞지 않는다 (프레임 인덱스/썸네일은 파일별로 따로 저장)
            (paths.cache_dir(rec.id) / "reframe_dets.json").unlink(missing_ok=True)
        except OSError:
            pass
        QTimer.singleShot(0, lambda: self.open_record(rec, replaced=True))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--selftest":  # 배포본 점검: 창 없이 결과 파일만 쓰고 종료
        from .selftest import run_selftest

        return run_selftest(args[1] if len(args) > 1 else None)
    if args and args[0] == "--selftest-export-ui" and len(args) > 1:  # CI: 실제 화면에서 내보내기 끝까지
        from .selftest_export import run_export_ui_selftest

        return run_export_ui_selftest(args[1])
    if args and args[0] == "--selftest-update-ui" and len(args) > 1:  # CI: 실제 화면에서 업데이트 창 흐름 점검
        from .selftest_ui import run_update_ui_selftest

        return run_update_ui_selftest(args[1])
    if (
        args and args[0] == "--selftest-update" and len(args) > 1
    ):  # CI: 실제 업데이트 경로(실행기 → 설치 → 다시 실행) 점검
        import os
        from pathlib import Path

        from . import updater

        diag = updater.update_dir() / "selftest_update.txt"
        try:
            pid = updater.launch_installer(Path(args[1]))
            diag.write_text(f"spawned pid={pid}\nexe={sys.executable}\n", encoding="utf-8")
        except Exception:  # noqa: BLE001
            import traceback

            diag.write_text(traceback.format_exc(), encoding="utf-8")
        os._exit(0)
    install_crash_logging()
    return App().run()


_fatal_file = None


def install_crash_logging() -> None:
    """앱이 오류 창 없이 갑자기 꺼질 때 원인을 남긴다.
    - 네이티브 충돌(접근 위반 등): faulthandler 가 모든 스레드의 위치를 logs/fatal.log 에
    - 작업 스레드(렌더링, 분석)의 처리 못 한 예외: logs/crash.log 에 (창은 띄우지 않음)"""
    import faulthandler
    import threading
    import time as _time

    global _fatal_file
    try:
        ff = paths.logs_dir() / "fatal.log"
        if ff.is_file() and ff.stat().st_size > 512_000:  # 너무 커지면 뒷부분만 남긴다
            ff.write_text(ff.read_text(encoding="utf-8", errors="replace")[-128_000:], encoding="utf-8")
        _fatal_file = ff.open("a", encoding="utf-8")
        _fatal_file.write(f"\n==== 실행 {_time.strftime('%Y-%m-%d %H:%M:%S')} ====\n")
        _fatal_file.flush()
        faulthandler.enable(file=_fatal_file, all_threads=True)
    except OSError:
        pass

    def thread_hook(args):
        try:
            text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            with (paths.logs_dir() / "crash.log").open("a", encoding="utf-8") as f:
                f.write(f"[스레드 {getattr(args.thread, 'name', '?')}] {_time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}\n")
        except OSError:
            pass

    threading.excepthook = thread_hook
