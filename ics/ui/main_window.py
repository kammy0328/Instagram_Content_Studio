"""편집 창: 상단(프로젝트·작업 탭·내보내기) / 중앙(미리보기) / 하단(컷 목록·타임라인) / 우측(선택 구간 설정)."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QImage, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..core import cuts as cuts_mod
from ..core.layout import LayoutParams, compute_geometry
from ..core.model import FEED_MAX_FINAL
from ..render import engine
from ..render.planner import plan_render
from ..render.queue import RenderQueue
from . import icons, motion, theme
from .credits_page import CreditsPage
from .cutstrip import CutScrubber, CutStrip
from .dialogs import (
    ExportChooser,
    IdDictionaryDialog,
    MediaReportDialog,
    ReadyDialog,
    RenderDialog,
    ShortcutsDialog,
    XmlImportDialog,
)
from .frameless import ChromeDialog, FramelessHelper, window_buttons
from .panels import FeedPanel, SelectionPanel, TransportBar
from .preview import PreviewWidget
from .services import (
    CoverRecommender,
    Decoder,
    FrameService,
    LetterboxService,
    PlaybackEngine,
    ProxyBuilder,
    ReframeService,
    ThumbService,
    np_to_qimage,
)
from .settings import DEFAULT_SHORTCUTS, Settings
from .timeline import TimelineWidget
from .widgets import ElidedLabel, NavTabs, icon_button, is_text_input, later, menu_button, studio_icon


class StillLoader(QObject):
    loaded = Signal(int, object)

    def load(self, token: int, info, index, frame: int, geo) -> None:
        def work():
            try:
                arr = engine.decode_still_rgb(info, index, frame, geo)
                self.loaded.emit(token, np_to_qimage(arr))
            except Exception:  # noqa: BLE001
                self.loaded.emit(token, None)

        threading.Thread(target=work, daemon=True).start()


class StillZoomDialog(ChromeDialog):
    def __init__(self, img: QImage, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"스틸 확대 (100%) - {img.width()}×{img.height()}")
        self.resize(min(1100, img.width() + 40), min(860, img.height() + 40))
        v = QVBoxLayout(self)
        sc = QScrollArea()
        lb = QLabel()
        lb.setPixmap(QPixmap.fromImage(img))
        sc.setWidget(lb)
        v.addWidget(sc)


class EditorWindow(QMainWindow):
    saveStatus = Signal(str, str)
    requestProjects = Signal()
    requestReopen = Signal()  # 마스터링 영상을 바꾼 뒤 새 영상으로 다시 열기
    jobSignal = Signal(object)
    queueFinished = Signal()
    closed = Signal()  # 창이 실제로 닫혔을 때 (렌더 중 취소한 경우는 발생하지 않음)

    def __init__(self, project, settings: Settings, iddict, cache_dir: Path, progress=None):
        super().__init__()
        # progress(): 만드는 도중 몇 번 불러 로딩 화면이 다시 그려지게 한다 (창 생성은 UI 스레드에서만 가능하므로 단계 사이에 숨을 돌림)
        self._progress = progress
        self.project, self.settings, self.iddict = project, settings, iddict
        self._cache_dir = cache_dir
        info, index = project.media, project.index
        self.setWindowTitle(f"{project.rec.name} - Instagram Content Studio")
        self.resize(1480, 920)
        self.setWindowIcon(studio_icon())
        self.setStyleSheet(theme.stylesheet())
        # ---- 서비스
        self.decoder = Decoder(info, index)
        self.frames = FrameService(self.decoder)
        self.thumbs = ThumbService(self.decoder, cache_dir, info, coarse=False)  # 타임라인 전체 썸네일 줄이 없다
        # 컷 스트립용: 타임라인 썸네일보다 크고 거친 격자는 만들지 않는다 (보이는 컷만 생성)
        self.cut_thumbs = ThumbService(self.decoder, cache_dir, info, height=72, subdir="cut_thumbs", coarse=False)
        self.playback = PlaybackEngine(self.decoder, self.frames)
        self.proxy = ProxyBuilder(info, cache_dir)
        self.letterbox = LetterboxService(info, index, self)
        self.letterbox.finished.connect(self._letterbox_finished)
        self.reframer = ReframeService(info, index, self, cache_dir)
        self.cover_finder = CoverRecommender(self.reframer, self)
        self._reframe_queue: list[str] = []
        self.reframer.progress.connect(self._reframe_progress)
        self.reframer.finished.connect(self._reframe_finished)
        self._crop_pending: set[tuple[str, str | None]] = set()
        self._crop_result = None
        self.render_queue: RenderQueue | None = None
        self.render_dialog: RenderDialog | None = None
        self._audio_notices: set[str] = set()
        self.tab = "story"
        self.playhead = max(0, min(project.state.playhead, max(0, index.count - 1)))
        self.cover_mode = False
        self.sel_ids: list[int] = []  # 선택된 컷 id (컷 스트립이 원본)
        self._range_source = "manual"  # FEED 영상 추가 구간의 출처: 'cuts'(선택한 컷) | 'manual'(In/Out 직접 지정)
        self.rate_level = 0
        self._refresh_pending = False
        self._layout_group = False
        self._closing = False
        self._over_notified = False
        self._tick()
        self._build_ui()
        self._frameless = FramelessHelper(self, self.centralWidget(), self._topbar_frame)
        self._tick()
        self.setAcceptDrops(True)  # 편집 XML 을 창에 끌어다 놓으면 바로 컷을 자른다
        self._build_actions()
        self._tick()
        # ---- 연결
        project.add_listener(self._on_project_change)
        project.status_listeners.append(lambda s, m: self.saveStatus.emit(s, m))
        self.saveStatus.connect(self._on_save_status)
        self.frames.frameReady.connect(self._on_frame_ready)
        self.playback.imageReady.connect(self._on_play_image)
        self.playback.stateChanged.connect(self.transport.set_playing)
        self.playback.positionChanged.connect(self._on_play_pos)
        self.jobSignal.connect(self._on_job)
        self.queueFinished.connect(self._on_queue_finished)
        self.proxy.progress.connect(lambda p: self.proxy_lbl.setText(f"· 미리보기 준비 중 {int(p * 100)}%"))
        self.proxy.finished.connect(self._on_proxy_done)
        self.proxy.audioReady.connect(self._on_audio_ready)
        self.wavePeaks.connect(lambda pk: self.timeline.set_peaks(pk))
        self.proxy.audioFailed.connect(self._on_audio_failed)
        self.preview.set_source_size(info.display_w, info.display_h)
        self._init_audio_ui()
        # 이미 만들어 둔 프록시가 있어도 항상 시작한다: 없는 것만 만들고, 소리 연결과 프록시 색인 로드를 같은 경로로 처리한다
        self.proxy.start()
        self._tick()
        self._apply_ui_state()
        self.goto(self.playhead)
        self._refresh()
        QTimer.singleShot(150, self.timeline.fit)
        QTimer.singleShot(0, self._resume_letterbox)

    # ================================================================ UI 구성
    def _tick(self) -> None:
        if self._progress is not None:
            try:
                self._progress()
            except Exception:  # noqa: BLE001  (로딩 화면이 이미 닫혔어도 창 만들기는 계속)
                self._progress = None

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._topbar())
        self._tick()
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._editor_page())
        self._tick()
        self.credits = CreditsPage(self.project, self.iddict)
        self.credits.toast.connect(self.toast)
        self.credits.openDictionary.connect(lambda: IdDictionaryDialog(self.iddict, self).exec())
        self.pages.addWidget(self.credits)
        body.addWidget(self.pages, 1)
        outer.addLayout(body, 1)
        self.toast_lbl = QLabel("", root)
        self.toast_lbl.setObjectName("toast")
        self.toast_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.toast_lbl.hide()
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(lambda: motion.fade_out(self.toast_lbl, motion.NORMAL))

    def _topbar(self) -> QWidget:
        """한 줄짜리 상단바: 뒤로 · 제목/상태 | 작업 탭(가운데) | 실행 취소 · 도구 · 게시 · 내보내기 · 창 단추."""
        f = QFrame()
        f.setObjectName("topbar")
        f.setFixedHeight(54)
        h = QHBoxLayout(f)
        h.setContentsMargins(10, 0, 0, 0)
        h.setSpacing(8)
        b = icon_button("arrow-left", "프로젝트 목록으로 돌아가기", self._to_projects, size=32, color=theme.MUTED)
        h.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        titles.setContentsMargins(0, 0, 0, 0)
        self.title_lbl = ElidedLabel()
        self.title_lbl.setObjectName("title")
        titles.addWidget(self.title_lbl)
        status = QHBoxLayout()
        status.setSpacing(8)
        self.save_lbl = QLabel("● 저장됨")
        self.save_lbl.setObjectName("status")
        status.addWidget(self.save_lbl)
        self.nav_info = QLabel("")
        self.nav_info.setObjectName("status")
        status.addWidget(self.nav_info)
        self.proxy_lbl = ElidedLabel()
        self.proxy_lbl.setObjectName("status")
        status.addWidget(self.proxy_lbl, 1)
        titles.addLayout(status)
        left = QWidget()
        left.setLayout(titles)
        left.setMinimumWidth(120)
        h.addWidget(left, 1, Qt.AlignmentFlag.AlignVCenter)
        # ---- 작업 탭 (가운데): 고른 탭 표시가 미끄러져 옮겨 간다
        self.nav_tabs = NavTabs(
            (
                ("story", "STORY", "smartphone", "9:16 · 최대 60초"),
                ("reels", "REELS", "clapperboard", "영상 + 커버"),
                ("feed", "FEED", "layout-grid", "캐러셀 · 최대 20개"),
                ("credits", "CREDITS", "text", "크레딧과 캡션"),
            )
        )
        self.nav_tabs.tabClicked.connect(self.set_tab)
        self.nav_btns: dict[str, QPushButton] = dict(self.nav_tabs.buttons)
        self.nav_btns["story"].setChecked(True)
        h.addWidget(self.nav_tabs, 0, Qt.AlignmentFlag.AlignCenter)
        # ---- 오른쪽 동작
        right = QHBoxLayout()
        right.setSpacing(4)
        right.addStretch(1)
        self.render_lbl = ElidedLabel()
        self.render_lbl.setObjectName("status")
        self.render_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        right.addWidget(self.render_lbl, 1)
        self.b_undo = icon_button("undo-2", "실행 취소", self.do_undo, size=32)
        self.b_redo = icon_button("redo-2", "다시 실행", self.do_redo, size=32)
        right.addWidget(self.b_undo)
        right.addWidget(self.b_redo)
        more = menu_button("ellipsis", "도구", 32)
        menu = QMenu(more)
        menu.addAction(
            icons.icon("film", theme.MUTED, 14),
            "영상 정보",
            later(lambda: MediaReportDialog(self.project.media, self).exec()),
        )
        menu.addAction(icons.icon("file-input", theme.MUTED, 14), "마스터링 영상 교체…", later(self.replace_master))
        menu.addAction(icons.icon("keyboard", theme.MUTED, 14), "단축키 설정", later(self.open_shortcuts))
        menu.addSeparator()
        menu.addAction(icons.icon("check", theme.MUTED, 14), "업로드 준비", later(self.open_ready))
        menu.addAction(icons.icon("download", theme.MUTED, 14), "업데이트…", later(self.open_update))
        menu.addSeparator()
        menu.addAction(icons.icon("info", theme.MUTED, 14), "프로그램 정보", later(self.open_about))
        more.setMenu(menu)
        right.addWidget(more)
        right.addSpacing(6)
        bp = QPushButton("게시")
        bp.setIcon(icons.icon("send", theme.TEXT, 14))
        bp.setToolTip("Instagram 에 게시/예약합니다 (Cloudflare 중계 필요).")
        bp.clicked.connect(self.open_publisher)
        right.addWidget(bp)
        br = QPushButton("내보내기")
        br.setObjectName("primary")
        br.setToolTip("STORY · REELS · FEED 파일과 캡션을 확인하고 렌더링합니다.")
        br.clicked.connect(lambda _=False: self.open_render())
        right.addWidget(br)
        rw = QWidget()
        rw.setLayout(
            right
        )  # 최소 너비는 단추들이 정한다 (고정 최소값을 주면 좁은 창에서 '게시/내보내기' 글자가 잘렸다)
        h.addWidget(rw, 1, Qt.AlignmentFlag.AlignVCenter)
        h.addSpacing(6)
        # Windows 제목 표시줄 대신: 최소화 / 최대화·복원 / 닫기 (상단바 빈 곳을 끌면 창 이동, 더블클릭 최대화)
        h.addWidget(window_buttons(self), 0, Qt.AlignmentFlag.AlignTop)
        self._topbar_frame = f
        return f

    def _editor_page(self) -> QWidget:
        sp = QSplitter(Qt.Orientation.Vertical)
        sp.setContentsMargins(10, 10, 10, 10)
        sp.setChildrenCollapsible(False)
        top = QSplitter(Qt.Orientation.Horizontal)
        top.setChildrenCollapsible(False)
        # --- 중앙: 미리보기 (머리글 없이 화면을 최대한 크게) + 재생 줄
        center = QFrame()
        center.setObjectName("workspaceCard")
        cv = QVBoxLayout(center)
        cv.setContentsMargins(1, 1, 1, 0)
        cv.setSpacing(0)
        self.preview = PreviewWidget()
        cv.addWidget(self.preview, 1)
        self.transport = TransportBar(self.project)
        self.transport.playClicked.connect(self.toggle_play)
        self.transport.reverseClicked.connect(self.toggle_reverse)
        self.transport.stepClicked.connect(lambda d: self.step(d))
        self.transport.gotoClicked.connect(lambda w: self.goto(0 if w == "start" else self.project.count - 1))
        self.transport.frameEntered.connect(self.goto)
        self.transport.viewToggled.connect(self._view_toggled)
        self.transport.safe.toggled.connect(self._safe_toggled)
        self.transport.muteToggled.connect(self.set_muted)
        self.transport.volumeChanged.connect(self.set_volume)
        cv.addWidget(self.transport)
        self._center_card = center
        top.addWidget(center)
        # --- 우측 인스펙터
        self.inspector = QStackedWidget()
        self.inspector.setObjectName("inspector")
        self.story_panel = SelectionPanel("story", self.project, self.settings)
        self.reels_panel = SelectionPanel("reels", self.project, self.settings)
        self.feed_panel = FeedPanel(self.project, self.thumbs, self.settings)
        for w in (self.story_panel, self.reels_panel, self.feed_panel):
            w.setObjectName("inspectorBody")
            sc = QScrollArea()
            sc.setWidgetResizable(True)
            sc.setWidget(w)
            sc.setFrameShape(QFrame.Shape.NoFrame)
            sc.viewport().setAutoFillBackground(False)
            self.inspector.addWidget(sc)
        self.inspector.setMinimumWidth(330)
        self.inspector.setMaximumWidth(440)
        top.addWidget(self.inspector)
        top.setSizes([900, 370])
        top.setStretchFactor(0, 1)
        sp.addWidget(top)
        # --- 하단: 컷 도구 · 컷 목록 · 컷 확대 타임라인 · 전체 타임라인 (한 카드, 같은 바탕과 간격)
        bottom = QFrame()
        bottom.setObjectName("bottomCard")
        bv = QVBoxLayout(bottom)
        bv.setContentsMargins(1, 0, 1, 1)
        bv.setSpacing(0)
        bv.addWidget(self._cut_toolbar())
        self.cut_strip = CutStrip(self.project, self.cut_thumbs)
        self.cut_strip.selectionIdsChanged.connect(self._strip_selected)
        self.cut_strip.cutActivated.connect(self.goto)
        self.cut_strip.contextRequested.connect(self._show_cut_menu)
        self.cut_strip.reframe_info = self._cut_reframe_info
        bv.addWidget(self.cut_strip)
        # 컷 확대 타임라인 전용 썸네일 (타임라인 썸네일 요청과 서로 밀어내지 않게 따로, 디스크에 캐시)
        self.cutline_thumbs = ThumbService(
            self.decoder, self._cache_dir, self.project.media, height=48, subdir="cutline_thumbs", coarse=False
        )
        self.cut_scrub = CutScrubber(self.cutline_thumbs, float(self.project.fps))
        self.cut_scrub.scrubbed.connect(self._cut_scrubbed)
        bv.addWidget(self.cut_scrub)
        # 평소에는 접어 둔다 (하단을 가볍게). 컷을 프레임 단위로 다듬을 때만 펼침
        show = bool(self.settings.get("frame_strip", False))
        self.cut_scrub.setVisible(show)
        self.frame_strip_btn.setChecked(show)
        self.timeline = TimelineWidget(self.project, self.thumbs)
        self.timeline.playheadRequested.connect(self.goto)
        self.timeline.feedItemClicked.connect(self._feed_clicked)
        bv.addWidget(self.timeline)
        sp.addWidget(bottom)
        sp.setSizes([640, 270])
        sp.setStretchFactor(0, 1)
        # --- 패널 연결
        for which, panel in (("story", self.story_panel), ("reels", self.reels_panel)):
            panel.presetClicked.connect(lambda p, w=which: self.apply_preset(w, p))
            panel.fromCutsClicked.connect(self.cuts_to_inout)
            panel.layout_editor.reframeRequested.connect(lambda w=which: self.request_reframe(w))
            panel.layout_editor.reframeSomeRequested.connect(
                lambda w=which: self.request_reframe(w, self._reframe_target_keys(w))
            )
            panel.layout_editor.reframeReset.connect(lambda w=which: self.project.clear_cut_x(w))
            panel.layout_editor.reframeCancel.connect(self._cancel_reframe)
            panel.layout_editor.pan_check.setChecked(bool(self.settings.get("reframe_pan", True)))
            panel.layout_editor.panToggled.connect(self._pan_toggled)
            panel.layoutLive.connect(lambda lp, w=which: self._layout_live(w, lp))
            panel.layoutCommit.connect(lambda _lp: self._layout_commit())
            panel.layout_editor.cropRequested.connect(lambda again, w=which: self._request_letterbox(w, again))
        self.story_panel.overlayChanged.connect(self.project.set_story_overlay)
        self.reels_panel.coverSet.connect(lambda: self.project.set_cover_frame(self.playhead))
        self.reels_panel.coverGoto.connect(self._goto_cover)
        self.reels_panel.coverSuggest.connect(self.suggest_cover)
        self.cover_finder.progress.connect(self._cover_progress)
        self.cover_finder.finished.connect(self._cover_found)
        self.reels_panel.coverChanged.connect(lambda a, o: self.project.set_cover_grid(a, o))
        self.reels_panel.coverPreview.connect(self._cover_preview)
        self.reels_panel.coverRatioChanged.connect(self._set_cover_ratio)
        self.reels_panel.coverLayoutLive.connect(lambda lp: self._layout_live("cover", lp))
        self.reels_panel.coverLayoutCommit.connect(lambda _lp: self._layout_commit())
        self.reels_panel.cover_layout.cropRequested.connect(lambda again: self._request_letterbox("cover", again))
        fp = self.feed_panel
        fp.addStill.connect(self.add_still)
        fp.addVideo.connect(self.add_video)
        fp.itemSelected.connect(self._feed_selected)
        fp.includeToggled.connect(lambda i, v: self._feed_include(i, v))
        fp.deleteClicked.connect(self._feed_delete)
        fp.ratioChanged.connect(self._set_feed_ratio)
        fp.orderChanged.connect(self.project.set_feed_order)
        fp.layoutLive.connect(lambda lp: self._layout_live("feed", lp))
        fp.layoutCommit.connect(lambda _lp: self._layout_commit())
        fp.layout_editor.cropRequested.connect(lambda again: self._request_letterbox("feed", again))
        fp.setIn.connect(self.set_in)
        fp.setOut.connect(self.set_out)
        fp.inOutEntered.connect(self._feed_inout_entered)
        fp.playItem.connect(self._feed_play)
        # --- 미리보기 드래그
        self.preview.dragStarted.connect(lambda: self.project.begin_group("화면 위치 조정"))
        self.preview.dragFinished.connect(self.project.end_group)
        self.preview.layoutChanged.connect(self._preview_layout_dragged)
        self.preview.hDragged.connect(self._preview_h_dragged)
        self.preview.hDragFinished.connect(self._preview_h_drag_finished)
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._layout_commit)
        return sp

    def _cut_toolbar(self) -> QWidget:
        f = QFrame()
        f.setObjectName("timelineToolbar")
        h = QHBoxLayout(f)
        h.setContentsMargins(10, 8, 10, 8)
        h.setSpacing(4)

        def btn(text, fn, tip="", checkable=False, icon=None):
            b = QPushButton(text)
            b.setObjectName("compact")
            b.setToolTip(tip)
            if icon:
                b.setIcon(icons.icon(icon, theme.TEXT, 14, on="#ffffff"))
                b.setIconSize(QSize(14, 14))
            b.clicked.connect(fn)
            b.setCheckable(checkable)
            h.addWidget(b)
            return b

        btn(
            "XML 불러오기",
            self.import_xml,
            "Premiere/FCP7 XML · FCPXML · EDL: 고르면 바로 컷이 잘립니다. 창에 끌어다 놓아도 됩니다.",
            icon="file-input",
        )
        h.addSpacing(4)
        btn("병합", self.merge_selected, "선택한 연속 컷을 하나로 병합 (M) · 오른쪽 클릭 메뉴에서도 가능", icon="merge")
        btn(
            "컷 나누기",
            self.split_at_playhead,
            "재생 헤드 위치에서 컷을 둘로 나눔 (C) · 재생 헤드 프레임이 뒤쪽 컷의 첫 프레임",
            icon="scissors",
        )
        more = menu_button("ellipsis", "추가 작업 (병합 해제, 원래 컷 복원, XML 세부 설정…)")
        menu = QMenu(more)
        menu.addAction("병합 해제", later(self.unmerge_selected))
        menu.addAction(icons.icon("rotate-ccw", theme.MUTED, 14), "원래 컷 복원", later(self.restore_cuts))
        menu.addSeparator()
        menu.addAction("XML 세부 설정으로 불러오기…", later(self.import_xml_advanced))
        act = menu.addAction("XML 불러온 뒤 인물 기준 자동 맞춤")
        act.setCheckable(True)
        act.setChecked(bool(self.settings.get("reframe_after_xml", False)))
        act.setToolTip("Fill 인 STORY / REELS 의 전체 컷을 XML 을 불러오자마자 자동으로 맞춥니다")
        act.toggled.connect(self._toggle_reframe_after_xml)
        self.reframe_after_xml_action = act
        more.setMenu(menu)
        h.addWidget(more)
        h.addSpacing(4)
        self.snap_btn = btn("스냅", self.toggle_snap, "스냅 켜기/끄기 (N)", checkable=True, icon="magnet")
        self.snap_btn.setChecked(True)
        self.frame_strip_btn = btn(
            "프레임",
            self.toggle_frame_strip,
            "지금 컷을 프레임 단위로 펼쳐 보는 띠 켜기/끄기 (컷 경계를 다듬을 때)",
            checkable=True,
            icon="scan",
        )
        h.addSpacing(10)
        self.cut_info = ElidedLabel()
        self.cut_info.setObjectName("hint")
        self.cut_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        h.addWidget(self.cut_info, 1)
        for name, tip, fn in (
            ("zoom-out", "타임라인 축소 (-)", lambda: self.timeline.zoom(0.8)),
            ("zoom-in", "타임라인 확대 (+)", lambda: self.timeline.zoom(1.25)),
            ("maximize-2", "전체 보기", lambda: self.timeline.fit()),
        ):
            h.addWidget(icon_button(name, tip, fn, size=28, icon_size=15, color=theme.MUTED))
        return f

    # ================================================================ 액션/단축키
    def _build_actions(self) -> None:
        self.actions: dict[str, QAction] = {}
        fn = {
            "play_pause": self.toggle_play,
            "shuttle_back": lambda: self.shuttle(-1),
            "shuttle_stop": self.playback.pause,
            "shuttle_fwd": lambda: self.shuttle(1),
            "step_back": lambda: self.step(-1),
            "step_fwd": lambda: self.step(1),
            "step_back_10": lambda: self.step(-10),
            "step_fwd_10": lambda: self.step(10),
            "goto_start": lambda: self.goto(0),
            "goto_end": lambda: self.goto(self.project.count - 1),
            "prev_cut": lambda: self.jump_cut(-1),
            "next_cut": lambda: self.jump_cut(1),
            "set_in": self.set_in,
            "set_out": self.set_out,
            "undo": self.do_undo,
            "redo": self.do_redo,
            "zoom_in": lambda: self.timeline.zoom(1.25),
            "zoom_out": lambda: self.timeline.zoom(0.8),
            "zoom_fit": self.timeline.fit,
            "add_still": self.add_still,
            "add_video": self.add_video,
            "merge_cuts": self.merge_selected,
            "split_cut": self.split_at_playhead,
            "toggle_mute": lambda: self.transport.mute_btn.toggle() if self.transport.mute_btn.isEnabled() else None,
            "toggle_view": lambda: self.transport.view_btn.toggle(),
            "toggle_snap": self.toggle_snap,
            "tab_story": lambda: self.set_tab("story"),
            "tab_reels": lambda: self.set_tab("reels"),
            "tab_feed": lambda: self.set_tab("feed"),
            "tab_credits": lambda: self.set_tab("credits"),
        }
        for name, (label, _d) in DEFAULT_SHORTCUTS.items():
            a = QAction(label, self)
            a.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            a.triggered.connect(lambda _=False, f=fn[name]: f())
            self.addAction(a)
            self.actions[name] = a
        self.apply_shortcuts()
        # 입력칸 밖(미리보기, 타임라인, 빈 곳, 단추)을 누르면 포커스가 작업 영역으로 옮겨 가 입력칸에서 빠져나온다.
        # Qt 는 누른 위젯이 포커스를 받지 않으면 부모 쪽으로 올라가며 ClickFocus 를 받는 위젯을 찾는다.
        # 그래야 제목을 고친 뒤 다른 곳을 누르고 Space 를 누르면 글자 대신 재생이 된다.
        self.centralWidget().setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        extra = QAction(self)
        extra.setShortcut(QKeySequence("Ctrl+Y"))
        extra.triggered.connect(self.do_redo)
        self.addAction(extra)
        extra2 = QAction(self)
        extra2.setShortcut(QKeySequence("+"))
        extra2.triggered.connect(lambda: self.timeline.zoom(1.25))
        self.addAction(extra2)

    def apply_shortcuts(self) -> None:
        for name, a in self.actions.items():
            a.setShortcut(QKeySequence(self.settings.shortcut(name)))

    def open_shortcuts(self) -> None:
        if ShortcutsDialog(self.settings, self).exec():
            self.apply_shortcuts()
            self.toast("단축키를 저장했습니다.")

    # ================================================================ 탭
    TAB_ORDER = ("story", "reels", "feed", "credits")

    def set_tab(self, key: str) -> None:
        prev = getattr(self, "tab", key)
        # 전환 효과: 바뀌기 전 화면을 찍어 두고(상태는 아래에서 즉시 바뀜), 바뀐 뒤 화면과 겹쳐 밀어 보인다
        trs: list[tuple[motion.Transition, int]] = []
        if prev != key and self.isVisible():
            d = 1 if self.TAB_ORDER.index(key) > self.TAB_ORDER.index(prev) else -1
            if "credits" in (prev, key):
                trs.append((motion.Transition(self.pages), 36 * d))
            else:
                trs.append((motion.Transition(self.inspector, theme.PANEL, radius=12), 28 * d))
                trs.append((motion.Transition(self.preview), 0))  # 미리보기는 제자리에서 겹쳐 바뀐다 (재생 줄은 그대로)
        self.tab = key
        self.nav_btns[key].setChecked(True)
        self.playback.pause()
        if key == "credits":
            self.pages.setCurrentIndex(1)
            self.credits.refresh()
        else:
            self.pages.setCurrentIndex(0)
            self.inspector.setCurrentIndex({"story": 0, "reels": 1, "feed": 2}[key])
            self.timeline.active = key
            if key != "reels":
                self.cover_mode = False
                self.reels_panel.cover_prev.blockSignals(True)
                self.reels_panel.cover_prev.setChecked(False)
                self.reels_panel.cover_prev.blockSignals(False)
            self._update_preview_layout()
            self.timeline.update()
            self.cut_strip.viewport().update()  # 컷 타일의 9:16 창/자동 표시는 탭(STORY/REELS)마다 다르다
        self.project.set_ui("tab", key)
        for tr, dx in trs:
            tr.play(dx=dx)

    # ================================================================ 이동/재생
    def goto(self, n: int, request: bool = True) -> None:
        n = self.project.index.clamp(n)
        if self.playback.playing and request:
            self.playback.pause()
        self.playhead = n
        self.project.set_playhead(n)
        self.timeline.set_playhead(n, follow=True)
        self.cut_strip.set_playhead(n, smooth=not self.playback.playing)
        self._follow_cut(n)
        self._update_cut_scrub(n)
        self.transport.set_frame(n)
        if request:
            self._request_display_frame()

    def _display_frame(self) -> int:
        """화면에 보여 줄 프레임. 커버 미리보기도 현재 재생헤드 프레임을 쓴다 (지정한 커버 프레임에 고정하지 않는다:
        다른 위치에서도 커버 크롭/그리드를 미리 볼 수 있어야 한다. 지정한 커버로 가려면 '커버 위치로 이동')."""
        return self.playhead

    def _request_display_frame(self) -> None:
        self.frames.request(self._display_frame())

    def _on_frame_ready(self, n: int, img: QImage) -> None:
        if self.playback.playing and self.playback.rate > 0:
            return
        if self.playback.playing and self.playback.rate < 0:  # 역재생: 디코딩이 끝나는 대로 최신 프레임을 바로 표시
            self._sync_reframe(n)
            self.preview.set_image(n, img)
            return
        if n == self._display_frame():
            self._sync_reframe(n)
            self.preview.set_image(n, img)

    def _on_play_image(self, n: int, img: QImage) -> None:
        self._sync_reframe(n)
        self.preview.set_image(n, img)

    # ---- 컷별 가로 위치 (STORY / REELS Fill 9:16)
    def _sync_reframe(self, n: int) -> None:
        """보여 줄 프레임이 속한 컷의 가로 위치로 미리보기 크롭을 맞춘다 (컷이 바뀔 때만 실제로 바뀐다)."""
        if self.cover_mode or self.tab not in ("story", "reels") or self.preview._drag is not None:
            return
        sel = self.project.state.story if self.tab == "story" else self.project.state.reels
        if sel.layout.mode != "fill":
            return
        px = self.project.pos_x_at(self.tab, n)
        if abs(self.preview.layout.pos_x - px) > 1e-9:
            self.preview.layout = replace(self.preview.layout, pos_x=px)
        self._sync_dets(n)

    def _sync_dets(self, n: int) -> None:
        """원본 보기에서 이 컷의 얼굴/사람 검출 결과를 겹쳐 보여 준다 (자동 맞춤이 왜 그 위치를 골랐는지 확인용)."""
        pv = self.preview
        show = (
            not self.cover_mode
            and self.tab in ("story", "reels")
            and not self.transport.view_btn.isChecked()
            and (self.project.state.story if self.tab == "story" else self.project.state.reels).layout.mode == "fill"
        )
        dets, k = [], None
        if show:
            c = next((c for c in self.project.state.cuts if c.start <= n < c.end), None)
            a, b = (c.start, c.end) if c else (0, self.project.count)  # 컷 정보가 없으면 영상 전체가 한 조각
            k, dets = self.reframer.dets_near(n, a, b)
        new = (k, [(d.x1, d.y1, d.x2, d.y2, d.face, getattr(d, "yaw", 0.0)) for d in dets])
        if getattr(pv, "debug_dets", None) != new:
            pv.debug_dets = new
            pv.update()

    def _cut_reframe_info(self, start: int, end: int):
        """컷 스트립 표시용: STORY/REELS Fill 구간과 겹치는 컷의 9:16 창 위치와 맞춤 출처."""
        if self.cover_mode or self.tab not in ("story", "reels"):
            return None
        sel = self.project.state.story if self.tab == "story" else self.project.state.reels
        if sel.layout.mode != "fill":
            return None
        m = self.project.media
        key = start if any(c.start == start for c in self.project.state.cuts) else -1

        def xfrac(px: float) -> tuple[float, float]:
            g = compute_geometry(m.display_w, m.display_h, "916", replace(sel.layout, pos_x=px))
            return g.crop_x / m.display_w, g.crop_w / m.display_w

        path = sel.cut_path.get(key)
        if path:  # 인물 따라가기: 처음 창과 끝 창
            (x0, w), (x1, _w) = xfrac(path[0][1]), xfrac(path[-1][1])
            return sel.cut_x_src.get(key), x0, w, x1
        x, w = xfrac(sel.cut_x.get(key, sel.layout.pos_x))
        return sel.cut_x_src.get(key), x, w

    def _segment_key_at(self, which: str, frame: int) -> int:
        for s in self.project.reframe_segments(which):
            if s.start <= frame < s.end:
                return s.key
        for c in self.project.state.cuts:
            if c.start <= frame < c.end:
                return int(c.start)
        return -1

    def _preview_h_dragged(self, pos: float) -> None:
        self.preview.layout = replace(self.preview.layout, pos_x=pos)
        self.preview.update()

    def _preview_h_drag_finished(self, pos: float) -> None:
        if self.tab not in ("story", "reels") or self.cover_mode:
            return
        key = self._segment_key_at(self.tab, self.playhead)
        self.project.set_cut_x(self.tab, {key: pos}, label="컷 가로 위치", src="manual")
        self.cut_strip.viewport().update()
        self.toast("이 컷의 가로 위치를 옮겼습니다" if key != -1 else "가로 위치를 옮겼습니다")

    def _reframe_target_keys(self, which: str) -> list[int]:
        """'지금 컷만' 대상: 선택한 컷 또는 재생 헤드가 있는 컷 (구간 밖이어도 된다)."""
        segs = self.project.reframe_segments(which, whole=True)
        if self.sel_ids:
            starts = {c.start for c in self.project.state.cuts if c.id in self.sel_ids}
            keys = [s.key for s in segs if s.key in starts]
            if keys:
                return keys
        return [self._segment_key_at(which, self.playhead)]

    def request_reframe(self, which: str, keys: list[int] | None = None) -> None:
        """keys 가 없으면 영상 전체의 모든 컷(구간 밖 포함), 있으면 그 컷들만 자동 맞춤."""
        p = self.project
        sel = p.state.story if which == "story" else p.state.reels
        if self.reframer.busy:
            return
        if sel.layout.mode != "fill":
            p.set_selection_layout(which, replace(sel.layout, mode="fill"))
        segs = p.reframe_segments(which, whole=True)
        if keys is not None:
            segs = [s for s in segs if s.key in set(keys)]
            if not segs:
                self.toast("자동으로 맞출 컷을 고르세요.")
                return
        panel = self.story_panel if which == "story" else self.reels_panel
        if self.reframer.start(which, sel.layout, segs, keys, pan=self.pan_enabled()):
            panel.layout_editor.set_reframe_status("인물을 찾는 중… 0%", busy=True)

    def _pan_toggled(self, on: bool) -> None:
        """'컷 안에서 인물 따라가기' 는 STORY/REELS 공통 설정 (두 탭 체크 상자를 함께 맞춘다)."""
        self.settings.set("reframe_pan", bool(on))
        for panel in (self.story_panel, self.reels_panel):
            cb = panel.layout_editor.pan_check
            if cb.isChecked() != on:
                cb.blockSignals(True)
                cb.setChecked(on)
                cb.blockSignals(False)

    def pan_enabled(self) -> bool:
        return bool(self.settings.get("reframe_pan", True))

    def _cancel_reframe(self) -> None:
        self._reframe_queue = []
        self.reframer.cancel()

    def _reframe_progress(self, which: str, f: float) -> None:
        panel = self.story_panel if which == "story" else self.reels_panel
        panel.layout_editor.set_reframe_status(f"인물을 찾는 중… {int(f * 100)}%", busy=True)

    def _reframe_finished(self, which: str, res, error: str, keys) -> None:
        paths: dict = {}
        if isinstance(res, tuple):  # (컷별 위치, 패닝 경로)
            res, paths = res
        panel = self.story_panel if which == "story" else self.reels_panel
        if error:
            panel.layout_editor.set_reframe_status(error)
            self.toast(error)
            self._reframe_queue = []
            return
        if self._reframe_queue:  # XML 불러온 뒤 자동 맞춤: 다음 탭 (검출 결과를 다시 쓰므로 금방 끝난다)
            nxt = self._reframe_queue.pop(0)
            QTimer.singleShot(0, lambda: self.request_reframe(nxt))
        analyzed = [s.key for s in self.project.reframe_segments(which, whole=True)] if keys is None else list(keys)
        self.project.set_cut_x(
            which,
            res,
            replace_all=keys is None,
            label="인물 기준 자동 맞춤" if keys is None else "선택 컷 자동 맞춤",
            src="auto",
            analyzed=analyzed,
            paths=paths,
        )
        n = len(analyzed)
        msg = (
            f"컷 {n}개 중 {len(res)}개를 인물 기준으로 맞췄습니다"
            + (f" (그중 {len(paths)}개는 인물을 따라 움직임)" if paths else "")
            if res
            else "인물을 찾지 못해 위치를 바꾸지 않았습니다"
        )
        self.toast(msg + (" (실행 취소로 되돌릴 수 있음)" if res else ""))
        panel.layout_editor.set_reframe_status("")  # 분석 중 상태 해제 (버튼 다시 켜기)
        panel.refresh()
        self.cut_strip.viewport().update()
        self._update_preview_layout()
        self._sync_reframe(self.playhead)
        self.preview.update()

    def _scrub_range(self, n: int) -> tuple[int, int, str]:
        """컷 안 훑어보기 범위: 여러 컷을 고르면 고른 컷들의 처음~끝, 아니면 재생 헤드가 있는 컷."""
        cuts = self.project.state.cuts
        if len(self.sel_ids) > 1:
            idx = [i for i, c in enumerate(cuts) if c.id in self.sel_ids]
            if idx:
                return cuts[idx[0]].start, cuts[idx[-1]].end, f"#{idx[0] + 1}–{idx[-1] + 1}"
        i = cuts_mod.cut_index_at(cuts, n)
        if i is None:
            return 0, 0, ""
        return cuts[i].start, cuts[i].end, f"#{i + 1}"

    def _update_cut_scrub(self, n: int) -> None:
        if not hasattr(self, "cut_scrub"):
            return
        if not self.cut_scrub._drag:  # 끄는 동안에는 범위를 고정 (끝까지 가도 다음 컷으로 넘어가지 않게)
            rng = self._scrub_range(n)
            if (rng[0], rng[1]) != (self.cut_scrub.start, self.cut_scrub.end):
                cuts = self.project.state.cuts
                self.cut_scrub.prefetch(cuts, cuts_mod.cut_index_at(cuts, n))  # 지금 컷 앞뒤를 먼저 준비
            self.cut_scrub.set_range(*rng)
        self.cut_scrub.set_playhead(n)

    def _cut_scrubbed(self, n: int) -> None:
        self.goto(n)

    def _follow_cut(self, n: int) -> None:
        """재생 헤드가 다른 컷으로 넘어가면 컷 선택도 따라간다 (방향키, 재생 후 멈춤, 타임라인 이동).
        Shift/Ctrl 로 여러 컷을 고른 중이면 선택을 유지하고, FEED 에서 In/Out 을 직접 지정한 중이면 건드리지 않는다."""
        if len(self.sel_ids) > 1 or (self.tab == "feed" and self._range_source == "manual"):
            return
        i = cuts_mod.cut_index_at(self.project.state.cuts, n)
        if i is None:
            return
        cid = self.project.state.cuts[i].id
        if self.sel_ids != [cid]:
            self._set_cut_selection([cid])

    def _on_play_pos(self, n: int) -> None:
        self.playhead = n
        self.project.set_playhead(n)
        self.timeline.set_playhead(n, follow=True)
        self.cut_strip.set_playhead(n, smooth=False)
        self._follow_cut(n)
        self._update_cut_scrub(n)
        self.transport.set_frame(n)

    def _active_range(self) -> tuple[int, int] | None:
        st = self.project.state
        if self.tab in ("story", "reels"):
            sel = st.story if self.tab == "story" else st.reels
            return (sel.start, sel.end) if sel.enabled else None
        if self.tab == "feed":
            it = self.project.get_feed(self.feed_panel.current_id()) if self.feed_panel.current_id() else None
            if it is not None and it.kind == "video":
                return (it.start, it.end)
            a, b = st.ui.get("feed_in"), st.ui.get("feed_out")
            if a is not None and b is not None and b > a:
                return (a, b)
        return None

    def toggle_play(self) -> None:
        if self.playback.playing:
            self.playback.pause()
            self.rate_level = 0
            self.transport.set_rate("")
            return
        loop = self._active_range() if self.transport.loop.isChecked() else None
        start = self.playhead
        if loop and not (loop[0] <= start < loop[1]):
            start = loop[0]
        self.rate_level = 1
        self.playback.play(start, 1.0, loop)
        self._notify_audio_problem()

    def toggle_reverse(self) -> None:
        """역재생 버튼: 소리 없이 -1배속으로 거꾸로 재생, 재생 중이면 정지."""
        if self.playback.playing:
            self.playback.pause()
            self.rate_level = 0
            self.transport.set_rate("")
            return
        loop = self._active_range() if self.transport.loop.isChecked() else None
        start = self.playhead
        if loop and not (loop[0] < start <= loop[1]):
            start = loop[1] - 1
        self.transport.set_rate("-1×")
        self.playback.play(start, -1.0, loop)

    def shuttle(self, direction: int) -> None:
        cur = self.playback.rate if self.playback.playing else 0
        if direction > 0:
            rate = 1.0 if cur <= 0 else min(8.0, cur * 2)
        else:
            rate = -1.0 if cur >= 0 else max(-8.0, cur * 2)
        self.transport.set_rate(f"{rate:g}×")
        loop = self._active_range() if self.transport.loop.isChecked() else None
        self.playback.play(self.playhead, rate, loop)

    def step(self, d: int) -> None:
        self.playback.pause()
        self.goto(self.playhead + d)

    def jump_cut(self, d: int) -> None:
        cs = self.project.state.cuts
        if not cs:
            return
        starts = sorted({c.start for c in cs} | {cs[-1].end - 1})
        if d > 0:
            nxt = [s for s in starts if s > self.playhead]
            self.goto(nxt[0] if nxt else starts[-1])
        else:
            prv = [s for s in starts if s < self.playhead]
            self.goto(prv[-1] if prv else 0)

    # ================================================================ 구간/In-Out
    def apply_preset(self, which: str, preset: str) -> None:
        self._warn(self.project.apply_preset(which, self.playhead, preset))

    def set_in(self) -> None:
        p = self.project
        if self.tab == "feed":
            self._adopt_cut_range()
            p.set_ui("feed_in", self.playhead)
            if p.state.ui.get("feed_out", 0) <= self.playhead:
                p.set_ui("feed_out", min(p.count, self.playhead + 1))
            self._update_feed_pending()
            self.timeline.update()

    def set_out(self) -> None:
        p = self.project
        end = self.playhead + 1  # Out 은 현재 프레임을 포함
        if self.tab == "feed":
            self._adopt_cut_range()
            p.set_ui("feed_out", end)
            if p.state.ui.get("feed_in", 0) >= end:
                p.set_ui("feed_in", max(0, end - 1))
            self._update_feed_pending()

    def _feed_pending_range(self) -> tuple[int, int] | None:
        """FEED 영상 추가가 사용할 구간. 컷을 가장 최근에 선택했다면 선택한 컷들의 시작~끝(Shift 다중 선택이면 그 범위 전체),
        In/Out 을 직접 지정했다면 그 값이다. 예전에 남은 In/Out 이 새로 선택한 컷보다 우선하지 않도록 출처를 구분한다."""
        p = self.project
        if self._range_source == "cuts" and self.sel_ids:
            want = set(self.sel_ids)
            cs = [c for c in p.state.cuts if c.id in want]
            if cs:
                return min(c.start for c in cs), max(c.end for c in cs)
        ui = p.state.ui
        a, b = ui.get("feed_in"), ui.get("feed_out")
        if a is not None and b is not None and b > a:
            return int(a), int(b)
        return None

    def _adopt_cut_range(self) -> None:
        """선택한 컷 범위를 In/Out 값으로 확정한다 (이후 I/O 로 한쪽만 고쳐도 나머지는 컷 범위를 유지)."""
        if self._range_source == "cuts":
            r = self._feed_pending_range()
            if r:
                self.project.set_ui("feed_in", r[0])
                self.project.set_ui("feed_out", r[1])
            self._range_source = "manual"

    def _update_feed_pending(self) -> None:
        r = self._feed_pending_range()
        if r:
            self.feed_panel.set_pending(*r)
            return
        ui = self.project.state.ui
        self.feed_panel.set_pending(ui.get("feed_in", self.playhead), ui.get("feed_out", self.playhead + 1))

    def _feed_inout_entered(self, a: int, b: int) -> None:
        self._range_source = "manual"
        self.project.set_ui("feed_in", a)
        self.project.set_ui("feed_out", max(a + 1, b))
        self._update_feed_pending()

    # ================================================================ 피드
    def add_still(self) -> None:
        was = len(self.project.feed_included())
        it = self.project.add_feed_still(self.playhead)
        self.tab != "feed" and self.set_tab("feed")
        self.feed_panel.select(it.id)
        self.toast(f"스틸 추가: f{self.playhead} ({self.project.tc(self.playhead)})")
        self._check_over(was)

    def add_video(self) -> None:
        p = self.project
        r = self._feed_pending_range()
        if r is None:
            self.toast("In/Out 을 지정하세요 (I / O) 또는 컷을 선택하세요.")
            return
        a, b = r
        was = len(p.feed_included())
        it, msg = p.add_feed_video(a, b)
        self._warn(msg)
        self.tab != "feed" and self.set_tab("feed")
        self.feed_panel.select(it.id)
        self.toast(f"영상 추가: {p.seconds(it.start, it.end):.2f}초")
        self._check_over(was)

    def _check_over(self, was: int) -> None:
        now = len(self.project.feed_included())
        if now > FEED_MAX_FINAL >= was:
            self.toast(
                f"피드가 {FEED_MAX_FINAL}개를 넘었습니다. 목록에서 체크를 해제하거나 삭제해 {FEED_MAX_FINAL}개 이하로 맞춰주세요."
            )

    def _feed_selected(self, item_id: str) -> None:
        it = self.project.get_feed(item_id)
        self.timeline.sel_feed = item_id
        if it:
            self.goto(it.start)
        self.feed_panel.refresh()
        self._update_preview_layout()
        self.timeline.update()

    def _feed_clicked(self, item_id: str) -> None:
        self.tab != "feed" and self.set_tab("feed")
        self.feed_panel.select(item_id)

    def _feed_include(self, item_id: str, v: bool) -> None:
        was = len(self.project.feed_included())
        self.project.set_feed_included([item_id], v)
        self._check_over(was)

    def _feed_delete(self, item_id: str) -> None:
        if (
            QMessageBox.question(self, "삭제", "이 피드 항목을 완전히 삭제할까요?\n(제외만 하려면 체크를 해제하세요)")
            == QMessageBox.StandardButton.Yes
        ):
            self.project.remove_feed(item_id)

    def _feed_play(self, item_id: str) -> None:
        it = self.project.get_feed(item_id)
        if it is None:
            return
        self.goto(it.start)
        if it.kind == "video":
            self.playback.play(it.start, 1.0, (it.start, it.end))

    def _set_cover_ratio(self, ratio: str) -> None:
        self.project.set_cover_ratio(ratio)
        self.toast("REELS 커버 비율: " + ("원본 비율" if ratio == "orig" else "9:16"))

    def _set_feed_ratio(self, ratio: str) -> None:
        self.project.set_feed_ratio(ratio)
        self.toast("FEED 출력 비율: " + ("원본 비율" if ratio == "orig" else "4:5"))

    # ================================================================ 컷
    def import_xml(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "편집 XML", "", "편집 정보 (*.xml *.fcpxml *.edl);;모든 파일 (*)")
        if p:
            self.import_xml_file(p)

    def import_xml_file(self, path: str) -> bool:
        """창 없이 바로 컷을 적용한다: 시퀀스/트랙/오프셋은 자동으로 고르고, 이전 컷 편집은 덮어쓴다 (Ctrl+Z 로 복원)."""
        from ..core import xml_import as xmlmod
        from ..core.timecode import tc_to_frame

        p = self.project
        try:
            doc = xmlmod.parse_file(path, p.fps)
        except xmlmod.XmlError as e:
            self.toast(f"XML 을 읽지 못했습니다: {e}")
            return False
        tc0 = tc_to_frame(p.media.tc_start, p.fps) if p.media and p.media.tc_start else None
        m = xmlmod.auto_map(doc, p.fps, p.count, tc0)
        if m is None:
            self.toast("XML 에서 이 영상에 맞는 컷을 찾지 못했습니다.")
            return False
        meta = {
            "file": path,
            "format": doc.format,
            "sequence": m.sequence.name,
            "track": m.track.label,
            "offset": m.report.offset,
            "xml_fps": str(m.sequence.fps),
            "warnings": doc.warnings + m.report.warnings,
        }
        p.import_cuts(m.report.cuts, meta)
        self._set_cut_selection([])
        self.timeline.update()
        msg = f"컷 {len(p.state.cuts)}개를 잘랐습니다 · {Path(path).name}"
        if meta["warnings"]:
            msg += "  ·  확인 필요: " + meta["warnings"][0]
        self.toast(msg)
        if self.settings.get("reframe_after_xml", False):
            self._auto_reframe_after_xml()
        return True

    def _auto_reframe_after_xml(self) -> None:
        """설정이 켜져 있으면 XML 을 불러온 뒤 인물 기준 자동 맞춤 (STORY/REELS 는 위치를 함께 쓰므로 한 번만)."""
        st = self.project.state
        todo = [w for w, sel in (("story", st.story), ("reels", st.reels)) if sel.layout.mode == "fill"]
        if not todo or self.reframer.busy:
            return
        self.request_reframe(todo[0])

    def _toggle_reframe_after_xml(self, on: bool) -> None:
        self.settings.set("reframe_after_xml", bool(on))
        self.toast(
            "XML 을 불러오면 인물 기준 자동 맞춤까지 합니다" if on else "XML 을 불러와도 자동 맞춤은 하지 않습니다"
        )

    def import_xml_advanced(self) -> None:
        """시퀀스/트랙/오프셋을 직접 고르는 기존 창 (자동 선택이 틀렸을 때만)."""
        dlg = XmlImportDialog(self.project, self)
        p, _ = QFileDialog.getOpenFileName(self, "편집 XML", "", "편집 정보 (*.xml *.fcpxml *.edl);;모든 파일 (*)")
        if not p:
            return
        dlg.load(p)
        if dlg.doc is None:
            return
        if dlg.exec():
            self.toast(f"컷 {len(self.project.state.cuts)}개를 불러왔습니다.")
            self.timeline.update()

    # ---- 편집 XML 끌어다 놓기
    _XML_EXT = (".xml", ".fcpxml", ".edl")

    def _xml_from_mime(self, md) -> str | None:
        for u in md.urls() if md.hasUrls() else []:
            f = u.toLocalFile()
            if f and f.lower().endswith(self._XML_EXT):
                return f
        return None

    def dragEnterEvent(self, e):  # noqa: N802
        if self._xml_from_mime(e.mimeData()):
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e):  # noqa: N802
        if self._xml_from_mime(e.mimeData()):
            e.acceptProposedAction()
        else:
            super().dragMoveEvent(e)

    def dropEvent(self, e):  # noqa: N802
        f = self._xml_from_mime(e.mimeData())
        if f:
            e.acceptProposedAction()
            QTimer.singleShot(0, lambda: self.import_xml_file(f))
        else:
            super().dropEvent(e)

    def _set_cut_selection(self, ids: list[int]) -> None:
        """컷 선택을 타임라인과 컷 스트립에 함께 반영한다."""
        self.sel_ids = list(ids)
        self.cut_strip.refresh()  # 병합 직후처럼 컷 목록이 방금 바뀐 경우를 위해 타일을 먼저 맞춘다
        self.cut_strip.set_selected_ids(ids)
        self.timeline.update()
        self._on_cut_selection()

    def _strip_selected(self, ids: list) -> None:
        self.sel_ids = list(ids)
        self.timeline.update()
        self._on_cut_selection()

    def _on_cut_selection(self) -> None:
        self._update_cut_scrub(self.playhead)
        for panel in (self.story_panel, self.reels_panel):
            panel.set_cuts_selected(len(self.sel_ids))
        if self.sel_ids:
            self._range_source = "cuts"
        self._update_cut_info()
        self._update_feed_pending()

    def merge_selected(self) -> None:
        ids = self.sel_ids
        try:
            self.project.merge_cuts(ids)
        except ValueError as e:
            self.toast(str(e))
            return
        new = self.project.state.cuts
        merged = [c for c in new if c.merged]
        self._set_cut_selection([merged[-1].id] if merged else [])
        self.toast("컷을 병합했습니다 (원본/XML 은 변경되지 않음)")

    def unmerge_selected(self) -> None:
        cs = [c for c in self.project.state.cuts if c.id in self.sel_ids and c.merged]
        if not cs:
            self.toast("병합된 컷을 선택하세요.")
            return
        self.project.begin_group("병합 해제")
        try:
            for c in cs:
                self.project.unmerge_cut(c.id)
        finally:
            self.project.end_group()
        self._set_cut_selection([])

    def split_at_playhead(self) -> None:
        """현재 재생 헤드 위치에서 컷을 나눈다. 재생 헤드 프레임이 뒤쪽 컷의 첫 프레임이 된다."""
        frame = self.playhead
        cs = self.project.state.cuts
        i = cuts_mod.cut_index_at(cs, frame)
        cid = cs[i].id if i is not None else None
        try:
            left, right = self.project.split_cut_at(frame)
        except ValueError as e:
            self.toast(str(e))
            return
        sel = list(self.sel_ids)
        if cid is not None and cid in sel:  # 나눈 컷이 선택돼 있었다면 두 조각을 함께 선택해 둔다
            k = sel.index(cid)
            sel[k : k + 1] = [left, right]
            self._set_cut_selection(sel)
        else:
            self.cut_strip.refresh(self.sel_ids)
        cuts = self.project.state.cuts
        if (
            tuple((c.start, c.end) for c in cuts) != self.cut_scrub._cuts_sig
        ):  # 컷이 바뀌면(XML, 나누기, 병합) 다시 준비
            self.cut_scrub.prefetch(cuts, cuts_mod.cut_index_at(cuts, self.playhead))
            self._update_cut_scrub(self.playhead)
            self.timeline.update()
        n = next(k for k, c in enumerate(self.project.state.cuts) if c.id == right) + 1
        self.toast(f"{self.project.tc(frame)} 에서 컷을 나눴습니다 (#{n - 1} | #{n})")

    def _build_cut_menu(self) -> QMenu:
        """컷 위 오른쪽 클릭 메뉴. 지금 선택/재생 헤드 상태에 맞게 항목을 켜고 끈다."""
        cs = self.project.state.cuts
        ids = list(self.sel_ids)
        sel = [c for c in cs if c.id in ids]
        sc = self.settings.shortcut

        def add(menu, key, text, fn, enabled=True, why=""):
            a = menu.addAction(text)
            a.setObjectName(key)
            a.setEnabled(enabled)
            if why and not enabled:
                a.setToolTip(why)
            a.triggered.connect(lambda _=False: fn())
            return a

        m = QMenu(self)
        m.setToolTipsVisible(True)
        err = cuts_mod.merge_error(cs, ids)
        label = f"선택한 {len(sel)}개 컷 병합" if len(sel) >= 2 else "병합 (컷을 2개 이상 선택하세요)"
        add(m, "merge", f"{label}\t{sc('merge_cuts')}", self.merge_selected, err is None, err or "")
        merged = [c for c in sel if c.merged]
        add(m, "unmerge", "병합 해제", self.unmerge_selected, bool(merged), "병합된 컷을 선택하세요.")
        m.addSeparator()
        serr = cuts_mod.split_error(cs, self.playhead)
        add(
            m,
            "split",
            f"현재 위치({self.project.tc(self.playhead)})에서 컷 나누기\t{sc('split_cut')}",
            self.split_at_playhead,
            serr is None,
            serr or "",
        )
        m.addSeparator()
        if self.tab in ("story", "reels"):
            w = self.tab
            add(
                m,
                "reframe_sel",
                f"선택한 컷 인물 기준 자동 맞춤 ({w.upper()})",
                lambda: self.request_reframe(w, self._reframe_target_keys(w)),
                bool(sel) and not self.reframer.busy,
                "컷을 선택하세요.",
            )
            add(
                m,
                "reframe_clear",
                "선택한 컷 가로 위치 가운데로",
                lambda: self.project.clear_cut_x(w, [c.start for c in sel]),
                bool(sel),
                "컷을 선택하세요.",
            )
            m.addSeparator()
            add(
                m,
                "to_inout",
                f"선택한 컷으로 {self.tab.upper()} 구간 지정",
                self.cuts_to_inout,
                bool(sel),
                "컷을 선택하세요.",
            )
        elif self.tab == "feed":
            add(m, "to_inout", "FEED 영상 구간으로 지정", self.cuts_to_inout, bool(sel), "컷을 선택하세요.")
            add(
                m,
                "add_video",
                f"FEED 에 영상으로 추가\t{sc('add_video')}",
                self.add_video,
                bool(sel),
                "컷을 선택하세요.",
            )
        return m

    def _show_cut_menu(self, global_pos) -> None:
        menu = self._build_cut_menu()
        self._popup(menu, global_pos)
        menu.deleteLater()

    def _popup(self, menu: QMenu, global_pos) -> None:
        menu.exec(global_pos)  # 메뉴가 닫힐 때까지 기다린다 (테스트에서는 이 메서드를 대체해 항목만 확인)

    def restore_cuts(self) -> None:
        if not self.project.state.orig_cuts:
            self.toast("복원할 원본 컷 목록이 없습니다 (XML 을 먼저 불러오세요).")
            return
        if (
            QMessageBox.question(
                self,
                "원래 컷 목록 복원",
                "병합과 경계 보정을 모두 되돌리고 XML 원본 컷 목록으로 복원합니다.\n"
                "(Undo 로 다시 되돌릴 수 있습니다) 계속할까요?",
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.project.restore_original_cuts()
            self._set_cut_selection([])

    def cuts_to_inout(self) -> None:
        cs = [c for c in self.project.state.cuts if c.id in self.sel_ids]
        if not cs:
            self.toast("컷을 선택하세요.")
            return
        a, b = min(c.start for c in cs), max(c.end for c in cs)
        if self.tab in ("story", "reels"):
            self._warn(self.project.set_range(self.tab, a, b))
        elif self.tab == "feed":
            self._range_source = "manual"
            self.project.set_ui("feed_in", a)
            self.project.set_ui("feed_out", b)
            self._update_feed_pending()
        self.goto(a)

    def toggle_snap(self) -> None:
        self.timeline.snap_on = not self.timeline.snap_on
        self.snap_btn.blockSignals(True)
        self.snap_btn.setChecked(self.timeline.snap_on)
        self.snap_btn.blockSignals(False)

    def _update_cut_info(self) -> None:
        """짧게: '57컷 · 선택 #33 · 8.05s'. XML 이름과 자세한 내용은 툴팁에."""
        cs = self.project.state.cuts
        if not cs:
            self.cut_info.setText("XML 을 불러오거나 창에 끌어다 놓으면 컷이 잘립니다")
            return
        sel = [c for c in cs if c.id in self.sel_ids]
        iss = self.project.cut_issues()
        xml_name = Path(str(self.project.state.xml_meta.get("file", ""))).name
        txt = f"{len(cs)}컷"
        if sel:
            nums = [cs.index(c) + 1 for c in sel]
            a, b = min(nums), max(nums)
            sec = self.project.seconds(min(c.start for c in sel), max(c.end for c in sel))
            txt += f" · 선택 #{a}" + (f"~#{b}" if b != a else "") + f" · {sec:.2f}s"
        if iss:
            txt += f" · ⚠ 겹침/빈 구간 {len(iss)}"
        self.cut_info.setText(txt)
        self.cut_info.setToolTip(
            (f"XML: {xml_name}\n" if xml_name else "") + "컷 정보는 STORY / REELS / FEED 공용입니다."
        )

    # ================================================================ 레이아웃 편집
    def _resume_letterbox(self) -> None:
        for target in ("story", "reels", "cover"):
            lp, _ = self._crop_target(target)
            if lp.auto_crop and lp.source_crop is None:
                self._request_letterbox(target)
        for item in self.project.state.feed:
            if item.layout.auto_crop and item.layout.source_crop is None:
                self._request_letterbox("feed", item_id=item.id)

    def _crop_target(self, target: str, item_id: str | None = None):
        p = self.project
        if target in ("story", "reels"):
            return getattr(p.state, target).layout, lambda lp: p.set_selection_layout(target, lp)
        if target == "cover":
            return p.state.cover.layout, p.set_cover_layout
        item = p.get_feed(item_id) if item_id else None
        if item:
            return item.layout, lambda lp: p.set_feed_layout(item_id, lp)
        return None, None

    def _request_letterbox(self, target: str, again: bool = False, item_id: str | None = None) -> None:
        if self._closing:
            return
        if target == "feed" and item_id is None:
            item_id = self.feed_panel.current_id()
        lp, _ = self._crop_target(target, item_id)
        if lp is None or not lp.auto_crop:
            return
        self._layout_commit()
        self._crop_pending.add((target, item_id))
        editors = {
            "story": self.story_panel.layout_editor,
            "reels": self.reels_panel.layout_editor,
            "cover": self.reels_panel.cover_layout,
            "feed": self.feed_panel.layout_editor,
        }
        editors[target].set_crop_busy(True)
        if self.letterbox.busy:
            return
        if self._crop_result is not None and not again:
            self._letterbox_finished(self._crop_result, "")
        else:
            self.toast("원본 전체에서 검정 띠를 감지하고 있습니다…", 5000)
            self.letterbox.start()

    def _letterbox_finished(self, crop, error: str) -> None:
        self.letterbox.busy = False
        if self._closing:
            return
        self._layout_commit()
        pending, self._crop_pending = self._crop_pending, set()
        if not error:
            self._crop_result = tuple(crop)
        self.project.begin_group("검정 띠 자동 크롭")
        try:
            for target, item_id in pending:
                lp, setter = self._crop_target(target, item_id)
                if lp is not None and lp.auto_crop:
                    setter(replace(lp, source_crop=tuple(crop)) if not error else replace(lp, auto_crop=False))
        finally:
            self.project.end_group()
        for editor in (
            self.story_panel.layout_editor,
            self.reels_panel.layout_editor,
            self.reels_panel.cover_layout,
            self.feed_panel.layout_editor,
        ):
            editor.set_crop_busy(False)
        self._on_project_change("state")
        if error:
            self.toast(error, 7000)
        elif tuple(crop) == (0, 0, self.project.media.display_w, self.project.media.display_h):
            self.toast("공통 검정 띠를 찾지 못해 원본 영역을 유지합니다.", 5000)
        else:
            self.toast(f"검정 띠 감지 완료 · 영상 영역 {crop[2]}×{crop[3]}", 5000)

    def _layout_live(self, target: str, lp: LayoutParams) -> None:
        if not self._layout_group:
            self.project.begin_group("화면 배치")
            self._layout_group = True
        p = self.project
        if target in ("story", "reels"):
            p.set_selection_layout(target, lp)
        elif target == "cover":
            p.set_cover_layout(lp)
        elif target == "feed":
            cid = self.feed_panel.current_id()
            if cid:
                p.set_feed_layout(cid, lp)
        self.preview.layout = lp
        self.preview.update()
        self._layout_timer.start(600)

    def _layout_commit(self) -> None:
        self._layout_timer.stop()
        if self._layout_group:
            self._layout_group = False
            self.project.end_group()

    def _preview_layout_dragged(self, lp: LayoutParams) -> None:
        p = self.project
        if self.cover_mode:
            p.set_cover_layout(lp)
        elif self.tab in ("story", "reels"):
            p.set_selection_layout(self.tab, lp)
        elif self.tab == "feed" and self.feed_panel.current_id():
            p.set_feed_layout(self.feed_panel.current_id(), lp)

    def _cover_preview(self, on: bool) -> None:
        self.cover_mode = on
        self._update_preview_layout()
        self._request_display_frame()

    def suggest_cover(self) -> None:
        """커버 추천: 다시 누르면 취소."""
        if self.cover_finder.busy:
            self.cover_finder.cancel()
            return
        m = self.project.media
        if m is None:
            return
        aspect = m.display_w / max(1, m.display_h)
        if self.cover_finder.start(self.project.count, float(self.project.fps), self.project.state.cuts, aspect):
            self._cover_progress(0.0)

    def _cover_progress(self, f: float) -> None:
        b = self.reels_panel.cover_suggest_btn
        b.setText(f"커버 찾는 중… {int(f * 100)}% (누르면 취소)")

    def _cover_found(self, items, error: str) -> None:
        from .cover_picker import CoverPickerDialog

        self.reels_panel.cover_suggest_btn.setText("커버 추천")
        if error:
            self.toast(error)
            return
        if not items:
            self.toast("초점이 맞은 정면 얼굴 프레임을 찾지 못했습니다")
            return
        dlg = CoverPickerDialog(items, self.project.tc, self)
        if dlg.exec() and dlg.chosen is not None:
            self.project.set_cover_frame(dlg.chosen)
            self.goto(dlg.chosen)
            self.toast("추천 프레임을 커버로 지정했습니다")

    def _goto_cover(self) -> None:
        f = self.project.state.cover.frame
        if f is not None:
            self.goto(f)

    def _safe_toggled(self, on: bool) -> None:
        self.preview.safe_zone = on
        self.preview.update()

    def _story_overlay_image(self):
        """STORY 출력 미리보기에 겹쳐 그릴 오버레이 (최종 렌더링과 같은 함수, 설정이 같으면 캐시 재사용)."""
        from ..render import overlay as ov_mod

        ov, m = self.project.state.story_overlay, self.project.media
        rec = self.project.rec
        if m is None or not ov_mod.active(ov, rec.title or rec.name, rec.artist):
            return None
        g = compute_geometry(m.display_w, m.display_h, "916", self.project.state.story.layout)
        key = (
            tuple(sorted(ov.to_dict().items())),
            rec.name,
            rec.artist,
            rec.title,
            g.canvas_w,
            g.canvas_h,
            g.pad_y,
            g.content_h,
            g.mode,
        )
        if getattr(self, "_ov_key", None) != key:
            self._ov_key = key
            self._ov_img = ov_mod.render(ov, g, rec.title or rec.name, rec.artist)[0]
        return self._ov_img

    def _view_toggled(self, _on: bool) -> None:
        """원본 보기 ↔ 출력 보기: 바뀌기 전 화면을 덮어 두고 새 화면과 겹쳐 바꾼다 (상태는 즉시)."""
        tr = motion.Transition(self.preview)
        self._update_preview_layout()
        tr.play(ms=motion.NORMAL)

    def _update_preview_layout(self) -> None:
        st = self.project.state
        view_out = self.transport.view_btn.isChecked()
        if self.cover_mode:
            kind, lp = self.project.cover_kind(), st.cover.layout
            self.preview.cover_grid = (st.cover.grid_aspect, st.cover.grid_offset)
            self.preview.label = "릴스 커버 미리보기 (현재 프레임 기준)"
        else:
            self.preview.cover_grid = None
            self.preview.label = ""
            if self.tab == "feed":
                kind = self.project.feed_kind()
                cid = self.feed_panel.current_id()
                it = self.project.get_feed(cid) if cid else None
                lp = it.layout if it else LayoutParams()
            else:
                kind = "916"
                lp = (st.story if self.tab == "story" else st.reels).layout
                if lp.mode == "fill":
                    lp = replace(lp, pos_x=self.project.pos_x_at(self.tab, self.playhead))
        self.preview.h_drag_enabled = self.tab in ("story", "reels") and not self.cover_mode
        ov_state = self.project.state.story_overlay
        self.preview.bg_dim = (
            ov_state.bg_dim if (self.tab == "story" and ov_state.bg_on and not self.cover_mode) else None
        )
        self.preview.overlay_img = (
            self._story_overlay_image() if (self.tab == "story" and not self.cover_mode) else None
        )
        if not (view_out or self.cover_mode):
            self.preview.label = "원본 보기"
        self.preview.set_output(view_out or self.cover_mode, kind, lp)
        self._sync_dets(self.playhead)

    # ================================================================ 렌더링 / 업로드 준비
    def open_render(self, sections: set[str] | None = None) -> None:
        if self.render_queue and self.render_queue.running and self.render_dialog:
            self.render_dialog.show()
            self.render_dialog.raise_()
            return
        if sections is None:
            st = self.project.state
            avail = {
                "story": bool(st.story.enabled),
                "reels": bool(st.reels.enabled),
                "feed": bool(self.project.feed_included()),
                "credits": True,
            }
            chooser = ExportChooser(avail, self)
            if chooser.exec() != QDialog.DialogCode.Accepted:
                return
            sections = chooser.selected()
        if "feed" in sections and self.project.feed_over_limit():
            QMessageBox.warning(
                self,
                "내보내기",
                f"피드 항목이 {FEED_MAX_FINAL}개를 넘었습니다. FEED 목록에서 체크를 해제하거나 삭제한 뒤 다시 시도하세요.",
            )
            return
        self.playback.pause()
        self.credits.flush_pending()
        plan = plan_render(self.project, sections=sections)
        self._check_black_edges(plan, sections)
        dlg = RenderDialog(plan, self)
        self.render_dialog = dlg
        dlg.startRequested.connect(lambda ow, d=dlg, pl=plan: self._start_render(pl, ow))
        dlg.cancelRequested.connect(lambda: self.render_queue and self.render_queue.cancel_all())
        dlg.retryRequested.connect(lambda: self.render_queue and self.render_queue.retry_failed())
        dlg.show()

    def _start_render(self, plan, overwrite: bool) -> None:
        self.project.autosaver.flush()
        self.render_queue = RenderQueue(
            self.project.media,
            self.project.index,
            plan.root,
            self.project.project_data_files(),
            on_update=lambda j: self.jobSignal.emit(j),
            on_finished=lambda: self.queueFinished.emit(),
        )
        self.render_queue.start(plan.jobs, overwrite)
        self.render_lbl.setText("렌더링 시작…")

    def _on_job(self, j) -> None:
        if self.render_dialog:
            self.render_dialog.jobUpdated.emit(j)
        if self.render_queue:
            jobs = self.render_queue.jobs
            done = len([x for x in jobs if x.status in ("done", "skipped", "error", "cancelled")])
            self.render_lbl.setText(
                f"렌더링 {done}/{len(jobs)} · {j.label} {int(j.progress * 100)}%"
                if j.status == "running"
                else f"렌더링 {done}/{len(jobs)}"
            )

    def _on_queue_finished(self) -> None:
        jobs = self.render_queue.jobs if self.render_queue else []
        fail = [j for j in jobs if j.status in ("error", "cancelled")]
        self.render_lbl.setText(
            f"렌더링 완료 ({len(jobs) - len(fail)}/{len(jobs)})" + (f" · 실패 {len(fail)}" if fail else "")
        )
        if self.render_dialog:
            self.render_dialog.finished_state()
        self.toast("렌더링이 끝났습니다." if not fail else f"렌더링 완료 - 실패/취소 {len(fail)}개 (재시도 가능)")

    def open_ready(self) -> None:
        ReadyDialog(self.project, self, self.toast).exec()

    def replace_master(self, path: str | None = None) -> None:
        """마스터링 영상을 다른 파일(새 마스터, 재출력본)로 바꾼다. 컷/구간/위치/크레딧은 그대로 두고,
        무엇이 그대로 맞는지(FPS/길이/해상도)를 보여 준 뒤 새 영상으로 프로젝트를 다시 연다."""
        import os

        from ..core.media import analyze, compare_masters
        from .loading import LoadingDialog, run_in_thread

        cur = self.project.rec.master_path
        if path is None:
            path, _ = QFileDialog.getOpenFileName(
                self,
                "마스터링 영상 교체",
                os.path.dirname(cur) if cur else "",
                "영상 (*.mp4 *.mov *.m4v *.mxf *.mkv);;모든 파일 (*)",
            )
        if not path:
            return
        if cur and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(cur)):
            self.toast("지금 쓰는 마스터링 영상과 같은 파일입니다.")
            return
        prog = LoadingDialog("새 영상 분석 중", self)
        prog.show()
        try:
            new = run_in_thread(analyze, path)
        except Exception as e:  # noqa: BLE001
            prog.close()
            QMessageBox.warning(self, "마스터링 영상 교체", f"파일을 읽을 수 없습니다.\n{e}")
            return
        prog.close()
        if new.errors:
            MediaReportDialog(new, self).exec()
            return
        lines, risky = compare_masters(self.project.media, new)
        box = QMessageBox(self)
        box.setWindowTitle("마스터링 영상 교체")
        box.setIcon(QMessageBox.Icon.Warning if risky else QMessageBox.Icon.Question)
        box.setText(f"{os.path.basename(cur)}\n→ {os.path.basename(path)}")
        box.setInformativeText("\n\n".join(lines) + "\n\n바꾼 뒤 프로젝트를 새 영상으로 다시 엽니다.")
        go = box.addButton("교체", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(go)
        box.exec()
        if box.clickedButton() is not go:
            return
        self.playback.pause()
        self.project.update_info(master_path=path)
        self.requestReopen.emit()

    def keyPressEvent(self, e):  # noqa: N802
        # 입력칸이 처리하지 않고 넘긴 Esc / Enter: 입력을 마치고 작업 영역으로 (그다음 Space 는 재생)
        fw = self.focusWidget()
        if e.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Return, Qt.Key.Key_Enter) and fw is not None and is_text_input(fw):
            if e.key() == Qt.Key.Key_Escape or isinstance(fw, QLineEdit):
                self.centralWidget().setFocus(Qt.FocusReason.OtherFocusReason)
                e.accept()
                return
        super().keyPressEvent(e)

    def open_about(self) -> None:
        from .about import AboutDialog

        AboutDialog(self).exec()

    def open_update(self) -> None:
        from .update_ui import check_and_prompt

        check_and_prompt(self.settings, self)

    def open_publisher(self) -> None:
        from .. import paths
        from ..publisher.secrets import default_secret_store
        from ..publisher.service import PublisherService
        from .publisher_dialog import PublisherDialog

        if getattr(self, "_pub_service", None) is None:
            d = paths.app_data_dir() / "publisher"
            d.mkdir(parents=True, exist_ok=True)
            self._pub_service = PublisherService(d, self.settings, default_secret_store(d / "secrets.json"))
        try:
            dlg = PublisherDialog(self.project, self._pub_service, self, self.toast)
        except Exception as e:  # noqa: BLE001 (출력 폴더 문제 등으로 창을 못 열어도 앱 오류 창 대신 이유를 알린다)
            QMessageBox.warning(self, "게시", f"게시 창을 열지 못했습니다.\n{type(e).__name__}: {e}")
            return
        dlg.exec()

    # ================================================================ Undo/Redo
    def do_undo(self) -> None:
        self._layout_commit()
        lab = self.project.undo()
        self.toast(f"실행 취소: {lab}" if lab else "되돌릴 작업이 없습니다.")

    def do_redo(self) -> None:
        lab = self.project.redo()
        self.toast(f"다시 실행: {lab}" if lab else "다시 실행할 작업이 없습니다.")

    # ================================================================ 갱신
    def _on_project_change(self, kind: str) -> None:
        if kind == "info":
            self._update_title()
        if not self._refresh_pending:
            self._refresh_pending = True
            QTimer.singleShot(0, self._refresh)

    def _refresh(self) -> None:
        self._refresh_pending = False
        if self._closing:
            return
        self._update_title()
        self.story_panel.refresh()
        self.reels_panel.refresh()
        self.feed_panel.refresh()
        self._update_feed_pending()
        self._update_preview_layout()
        self.timeline.update()
        self.cut_strip.refresh(self.sel_ids)
        self._update_cut_info()
        self.b_undo.setEnabled(self.project.can_undo())
        self.b_redo.setEnabled(self.project.can_redo())
        self.b_undo.setToolTip(f"실행 취소: {self.project.undo_label()}" if self.project.can_undo() else "")
        self.b_redo.setToolTip(f"다시 실행: {self.project.redo_label()}" if self.project.can_redo() else "")
        st = self.project.state
        n = len(self.project.feed_included())
        self.nav_btns["story"].set_state(st.story.enabled)
        self.nav_btns["reels"].set_state(st.reels.enabled)
        self.nav_btns["feed"].set_state(n > 0, str(n) if n else "")  # 0개면 숫자 대신 아무것도 표시하지 않음
        self.nav_btns["story"].setToolTip(
            "9:16 · 최대 60초 · " + ("구간 지정됨" if st.story.enabled else "구간 미지정")
        )
        self.nav_btns["reels"].setToolTip("영상 + 커버 · " + ("구간 지정됨" if st.reels.enabled else "구간 미지정"))
        self.nav_btns["feed"].setToolTip(f"캐러셀 · {n}/{FEED_MAX_FINAL}개")
        self._media_info = (
            f"{self.project.media.display_w}×{self.project.media.display_h} · "
            f"{float(self.project.fps):.3f} fps · {self.project.count}f"
        )
        self.nav_info.setText(self._media_info)
        if self.pages.currentIndex() == 1:
            self.credits.refresh()
        self._request_display_frame()

    def _update_title(self) -> None:
        r = self.project.rec
        self.title_lbl.setText(f"{r.name}" + (f" · {r.artist}" if r.artist else ""))
        self.setWindowTitle(f"{r.name} - Instagram Content Studio")

    def _apply_ui_state(self) -> None:
        ui = self.project.state.ui
        self.set_tab(ui.get("tab", "story"))

    def _on_save_status(self, status: str, msg: str) -> None:
        text, color = {
            "saved": ("● 저장됨", "#4cd08b"),
            "saving": ("저장 중…", "#f2b84b"),
            "dirty": ("● 변경됨", "#8c8c8c"),
            "error": ("⚠ 저장 오류", "#ff5d6c"),
        }[status]
        self.save_lbl.setText(text)
        self.save_lbl.setStyleSheet(f"color:{color};font-weight:700;")
        self.save_lbl.setToolTip(msg)
        if status == "error":
            self.toast(msg or "저장에 실패했습니다. 디스크 공간/권한을 확인하세요.", 6000)

    # ================================================================ 소리
    def _init_audio_ui(self) -> None:
        has = bool(self.project.media.has_audio)
        muted = bool(self.settings.get("audio_muted", False))
        self.playback.audio_enabled = not muted
        self.transport.set_audio_available(has)
        self.transport.set_muted(muted)
        vol = int(self.settings.get("audio_volume", 100))
        self.transport.set_volume(vol)
        self.playback.set_volume(vol / 100.0)
        if has:
            self.transport.set_audio_status("소리 준비 중…", "재생용 소리 파일을 만들고 있습니다.")

    def set_volume(self, value: int) -> None:
        """미리보기 음량 (0~100). 설정에 저장하고 재생 중에도 바로 반영한다 (렌더링 결과와 무관)."""
        self.settings.set("audio_volume", int(value))
        self.playback.set_volume(int(value) / 100.0)

    def set_muted(self, muted: bool) -> None:
        """미리보기 소리 끄기/켜기. 설정에 저장하고, 재생 중이면 바로 반영한다 (렌더링 결과에는 영향 없음)."""
        self.settings.set("audio_muted", bool(muted))
        self.playback.set_audio_enabled(not muted)
        self.transport.set_muted(muted)
        self.toast("소리를 껐습니다 (미리보기만 해당)" if muted else "소리를 켰습니다")
        if not muted:
            self._notify_audio_problem()

    wavePeaks = Signal(object)

    def _load_peaks(self, wav: str) -> None:
        """타임라인 소리 파형을 뒤에서 계산 (수 초짜리 일이라 화면을 막지 않게)."""
        import threading

        from .services import audio_peaks

        fps, count = float(self.project.fps), self.project.count

        def work():
            pk = audio_peaks(wav, fps, count)
            if pk is not None and not getattr(self, "_closing", False):
                try:
                    self.wavePeaks.emit(pk)
                except RuntimeError:  # 창이 이미 닫힘
                    pass

        threading.Thread(target=work, name="ics-peaks", daemon=True).start()

    def _on_audio_ready(self, wav: str) -> None:
        self._load_peaks(wav)
        self.playback.set_audio(wav)
        if self.playback.audio.ok:
            self.transport.set_audio_status("")
        else:
            self._on_audio_failed(self.playback.audio.error)

    def _on_audio_failed(self, why: str) -> None:
        self.transport.set_audio_status("⚠ 소리를 낼 수 없음", why)

    def _notify_audio_problem(self) -> None:
        """소리를 내야 하는데 못 내는 경우, 재생을 시작할 때 사유를 한 번 알린다 (조용히 무음이 되지 않도록)."""
        if not self.project.media.has_audio or not self.playback.audio_enabled:
            return
        a = self.playback.audio
        why = a.error if (not a.ok or a.error) else ""
        if not a.ok and not why:
            why = "소리 파일을 아직 준비하고 있습니다. 잠시 후 다시 재생하세요."
        if why:
            self.transport.set_audio_status("⚠ 소리를 낼 수 없음", why)
            if why not in self._audio_notices:
                self._audio_notices.add(why)
                self.toast(why, 6000)
        elif self.transport.audio_lbl.text():
            self.transport.set_audio_status("")

    def _on_proxy_done(self, ok: bool, err: str) -> None:
        if ok and self.proxy.index is not None:
            self.decoder.set_proxy(str(self.proxy.video_path), self.proxy.index)
            self.reframer.set_proxy(str(self.proxy.video_path), self.proxy.index)
            self.frames.clear_cache()
            self.proxy_lbl.setText("")
            self._request_display_frame()
        elif ok:
            self.proxy_lbl.setText("")
        else:
            self.proxy_lbl.setText("· 프록시 생성 실패, 원본으로 재생")
            self.proxy_lbl.setToolTip(err)

    # ================================================================ 기타
    def _check_black_edges(self, plan, sections) -> None:
        """내보내기 전 점검: STORY/REELS 구간의 첫/마지막 프레임이 거의 검정이면 알린다 (페이드, 컷 사이 검은 프레임)."""
        from ..render.planner import PlanIssue

        st = self.project.state
        for name, which, s in (("STORY", "story", st.story), ("REELS", "reels", st.reels)):
            if which not in sections or not s.enabled or s.length < 2:
                continue
            for side, f in (("첫", s.start), ("마지막", s.end - 1)):
                try:
                    rgb = self.reframer._decode(int(f), 64, 36)
                except Exception:  # noqa: BLE001 (점검일 뿐: 못 읽으면 건너뜀)
                    continue
                if float(rgb.mean()) < 6.0:
                    plan.issues.append(
                        PlanIssue(
                            "warn", f"{name} 구간의 {side} 프레임(f{int(f)})이 검은 화면입니다. 구간 끝을 확인하세요."
                        )
                    )

    def toggle_frame_strip(self) -> None:
        on = self.frame_strip_btn.isChecked()
        self.settings.set("frame_strip", on)
        w = self.cut_scrub
        full = w.sizeHint().height()

        def set_h(v):
            w.setMaximumHeight(int(v))

        def done():
            w.setMaximumHeight(16777215)
            if not self.frame_strip_btn.isChecked():
                w.setVisible(False)

        if on:
            w.setMaximumHeight(0)
            w.setVisible(True)
            self._update_cut_scrub(self.playhead)
            motion.animate_value(w, "_strip_anim", 0, full, set_h, motion.NORMAL, done)
        else:  # 펼칠 때와 같은 속도로 접는다
            motion.animate_value(w, "_strip_anim", w.height(), 0, set_h, motion.FAST, done)

    def toast(self, text: str, ms: int = 2600) -> None:
        """미리보기 아래쪽에 잠깐 떠오르는 알림 (타임라인/구간 막대를 가리지 않는다)."""
        lbl = self.toast_lbl
        was = lbl.isVisible() and lbl.graphicsEffect() is None
        lbl.setText(text)
        lbl.adjustSize()
        w = self.centralWidget()
        pv = self.preview
        top = pv.mapTo(w, pv.rect().topLeft())
        x = top.x() + (pv.width() - lbl.width()) // 2
        y = top.y() + pv.height() - lbl.height() - 18
        lbl.move(max(8, x), max(8, y))
        lbl.show()
        lbl.raise_()
        if not was:  # 이미 떠 있으면 글자만 바꾼다 (깜빡이지 않게)
            motion.slide_fade_in(lbl, 10, motion.NORMAL)
        self._toast_timer.start(ms)

    def _warn(self, msg: str) -> None:
        if msg:
            self.toast(msg, 4000)

    def _to_projects(self) -> None:
        self.requestProjects.emit()

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if not getattr(self, "_shown_once", False):  # 처음 열릴 때 살짝 페이드 (로딩 화면에서 자연스럽게 넘어가게)
            self._shown_once = True
            motion.window_fade_in(self, motion.NORMAL)

    def closeEvent(self, e) -> None:
        if self.render_queue and self.render_queue.running:
            m = QMessageBox.question(self, "렌더링 진행 중", "렌더링이 진행 중입니다. 취소하고 종료할까요?")
            if m != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
            self.render_queue.cancel_all()
            self.render_queue.wait(10)
        self._layout_commit()
        self.reframer.cancel()
        self.cover_finder.cancel()
        self.credits.flush_pending()
        try:
            self.project.close()
        except RuntimeError as err:
            QMessageBox.critical(self, "프로젝트 저장 실패", str(err))
            e.ignore()
            return
        self._closing = True
        self.playback.shutdown()
        self.proxy.cancel()
        self.letterbox.cancel()
        self.frames.stop()
        self.thumbs.stop()
        self.cut_thumbs.stop()
        self.cutline_thumbs.stop()
        super().closeEvent(e)
        self.closed.emit()
