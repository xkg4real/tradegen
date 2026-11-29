"""TRADEGEN's chart monitor. The desktop only reads research snapshots."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime

import flet as ft
import flet.canvas as cv

from chart_engine.monitor import ChartMonitor
from core.theme import active


_PAGE_SIZE = 20
_ACTIONS = {"BUY": "매수 검토", "HOLD": "보유", "SELL": "매도 검토", "WATCH": "관찰"}
_INDICATORS = {"trend50": "50일 이평 이격", "trend200": "200일 이평 이격", "momentum": "63일 모멘텀",
               "rsi": "RSI 신호", "macd": "MACD 히스토그램", "vol": "변동성 수축"}


def _remaining(snapshot: dict) -> float:
    if snapshot["mode"] == "replay":
        return float("inf")
    try:
        expires = datetime.fromisoformat(snapshot["valid_until"])
        if expires.utcoffset() is not None:
            return (expires - datetime.now(UTC)).total_seconds()
    except (KeyError, TypeError, ValueError):
        pass
    return 0


class ChartPage(ft.Container):
    def __init__(self, page: ft.Page):
        super().__init__(expand=True, padding=16)
        pal = active()
        self._host = page
        self._attached = True
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._stopping = False
        self._snapshot: dict | None = None
        self._rows: list[dict] = []
        self._offset = 0
        self._selected = None
        self._plot_width = 320

        self.path = ft.TextField(label="모니터 설정 파일 경로",
                                 value=os.environ.get("TRADEGEN_CHART_CONFIG", ""))
        self.start = ft.Button("모니터 시작", on_click=self._start)
        self.refresh = ft.OutlinedButton("지금 갱신", on_click=self._refresh, disabled=True)
        self.stop = ft.OutlinedButton("중지", on_click=self._stop, disabled=True)
        self.status = ft.Text("대기 중", weight=ft.FontWeight.W_600, color=pal.accent)
        self.detail = ft.Text("JSON 설정 파일의 경로를 입력하고 모니터를 시작하세요.", selectable=True)
        self.observation = ft.Text(size=13, selectable=True)
        self.proposals = ft.Text(size=14, selectable=True)
        self.indicators = ft.Text(size=13, selectable=True)
        self.prices = ft.Text(size=14, selectable=True)
        self.canvas = cv.Canvas(height=110, on_resize=self._resize)
        self.grid = ft.DataTable(
            columns=[ft.DataColumn(label) for label in ("순위", "종목", "점수", "가격 ($)", "연구 제안", "상태")],
            rows=[], column_spacing=18, horizontal_margin=6, data_row_min_height=34,
            data_row_max_height=38,
        )
        self.previous = ft.OutlinedButton("이전", on_click=self._previous)
        self.following = ft.OutlinedButton("다음", on_click=self._next)
        self.position = ft.Text(size=12)
        self.results = ft.Column([
            self.observation, self.proposals,
            ft.Divider(color=pal.border),
            self.prices, self.canvas, self.indicators,
            ft.Row([self.grid], scroll=ft.ScrollMode.AUTO),
            ft.Row([self.previous, self.position, self.following]),
        ], spacing=9, visible=False, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
        self.content = ft.Column([
            ft.Text("TRADEGEN 차트 모니터", size=26, weight=ft.FontWeight.BOLD),
            ft.Text("미국 주식·ETF의 기술지표 상대순위와 모의 매매 제안", color=pal.muted),
            self.path, ft.Row([self.start, self.refresh, self.stop], wrap=True),
            self.status, self.detail, self.results,
        ], spacing=10, scroll=ft.ScrollMode.AUTO, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def will_unmount(self):
        self._attached = False
        self._stopping = True
        if self._task and not self._task.done():
            self._task.get_loop().call_soon_threadsafe(self._wake.set)

    def _paint(self):
        if not self._attached:
            return
        if self._snapshot and self._snapshot["status"] == "ready" and _remaining(self._snapshot) <= 0:
            self._expired()
            self._wake.set()
        self._host.update()

    def _expired(self):
        self._clear()
        self.status.value = "시세 유효기간 경과"
        self.detail.value = "다음 갱신에서 최신 차트를 다시 확인합니다."

    def _clear(self):
        self._snapshot = None
        self._rows = []
        self.results.visible = False
        self.proposals.value = ""
        self.grid.rows = []
        self.canvas.shapes = []

    async def _start(self, _):
        if self._task is not None or not self._attached:
            return
        path = (self.path.value or "").strip()
        if not path:
            self.path.error = "설정 파일 경로를 입력하세요."
            self._paint()
            return
        self.path.error = None
        self.start.disabled = self.path.disabled = True
        self.stop.disabled = False
        self._offset = 0
        self._stopping = False
        self._wake.clear()
        self._task = asyncio.create_task(self._run(path))

    async def _stop(self, _):
        if self._task is None:
            return
        self._stopping = True
        self._wake.set()
        self._clear()
        self.refresh.disabled = self.stop.disabled = True
        self.status.value = "중지 중"
        self.detail.value = "진행 중인 조회가 끝나면 모니터를 다시 시작할 수 있습니다."
        self._paint()

    async def _refresh(self, _):
        if self._task is not None and not self.refresh.disabled:
            self.refresh.disabled = True
            self._wake.set()

    async def _run(self, path):
        try:
            self.status.value = "설정 확인 중"
            self.detail.value = ""
            self._paint()
            monitor = await asyncio.to_thread(ChartMonitor.from_config, path)
            while self._attached and not self._stopping:
                self._wake.clear()
                self._clear()
                self.refresh.disabled = True
                self.status.value = "차트 갱신 중"
                self.detail.value = ""
                self._paint()
                wait_time = monitor.refresh_interval
                try:
                    snapshot = await asyncio.to_thread(monitor.refresh)
                    if self._stopping or not self._attached:
                        break
                    ttl = _remaining(snapshot)
                    if ttl <= 0 and snapshot["status"] == "ready":
                        self._expired()
                    else:
                        self._show(snapshot)
                        if ttl > 0:
                            wait_time = min(wait_time, max(0, _remaining(snapshot)))
                except Exception as error:
                    if self._stopping or not self._attached:
                        break
                    self._clear()
                    self.status.value = "차트 갱신 실패"
                    self.detail.value = f"설정·시세 수신 상태를 확인하세요. 다음 주기에 재시도합니다 ({type(error).__name__})."
                self.refresh.disabled = False
                self._paint()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait_time)
                except TimeoutError:
                    pass
        except Exception as error:
            self.status.value = "모니터 설정 오류"
            self.detail.value = f"설정 파일의 경로와 항목을 확인한 뒤 다시 시작하세요 ({type(error).__name__})."
        finally:
            self._task = None
            self.start.disabled = self.path.disabled = False
            self.refresh.disabled = self.stop.disabled = True
            if self._stopping:
                self._clear()
                self.status.value = "중지됨"
                self.detail.value = ""
            self._paint()

    def _show(self, snapshot):
        self._snapshot = snapshot
        self._rows = sorted(snapshot["rows"], key=lambda r: (r["score"] is None, -(r["score"] or 0), r["symbol"]))
        self._offset = min(self._offset, max(0, (len(self._rows) - 1) // _PAGE_SIZE * _PAGE_SIZE))
        mode = "기록 재생" if snapshot["mode"] == "replay" else "토스 시세"
        ready = snapshot["status"] == "ready"
        self.status.value = f"{mode} · {'순위 산출 완료' if ready else '자료 불완전 · 판단 보류'}"
        self.detail.value = snapshot["message"]
        self.observation.value = (f"기준 시각 {snapshot['as_of']}   ·   적격 종목 {snapshot['universe_count']:,}개"
                                  f"   ·   점수 산출 {snapshot['scored_count']:,}개")
        if snapshot["mode"] == "toss" and ready:
            self.observation.value += f"   ·   유효 시각 {snapshot['valid_until']}까지"
        intents = [f"{r['symbol']} {_ACTIONS[r['action']]}" for r in self._rows
                   if ready and r["action"] in ("BUY", "HOLD", "SELL")]
        book = snapshot.get("book_basis")
        account_label = f"모의 계좌 제안 ({book})" if book else "모의 계좌 제안"
        self.proposals.value = f"{account_label}   " + (" / ".join(intents) if intents else "없음")
        self.results.visible = True
        self._table()
        if not any(r["symbol"] == self._selected for r in self._rows):
            self._selected = next((r["symbol"] for r in self._rows if r["chart"]), None)
        self._plot()

    def _table(self):
        page = self._rows[self._offset:self._offset + _PAGE_SIZE]
        ready = self._snapshot["status"] == "ready"
        self.grid.rows = []
        scores = [r["score"] for r in self._rows]
        for row in page:
            symbol, score, price = row["symbol"], row["score"], row["price"]
            rank = str(scores.index(score) + 1) if ready and score is not None else "—"
            values = [
                rank, ft.TextButton(symbol, data=symbol, on_click=self._choose),
                f"{score:.2f}" if ready and score is not None else "—",
                f"{price:,.4f}".rstrip("0").rstrip(".") if price is not None else "—",
                _ACTIONS.get(row["action"], "—") if ready else "보류", row["reason"] or "—",
            ]
            self.grid.rows.append(ft.DataRow(cells=[ft.DataCell(value) for value in values]))
        self.previous.disabled = self._offset == 0
        self.following.disabled = self._offset + _PAGE_SIZE >= len(self._rows)
        self.position.value = (f"{self._offset + 1}–{self._offset + len(page)} / {len(self._rows)}"
                               if page else "표시할 종목 없음")

    async def _previous(self, _):
        if self._snapshot and self._offset:
            self._offset -= _PAGE_SIZE
            self._table()
            self._paint()

    async def _next(self, _):
        if self._snapshot and self._offset + _PAGE_SIZE < len(self._rows):
            self._offset += _PAGE_SIZE
            self._table()
            self._paint()

    async def _choose(self, event):
        if self._snapshot:
            self._selected = event.control.data
            self._plot()
            self._paint()

    async def _resize(self, event):
        self._plot_width = event.width
        self._plot()
        self._paint()

    def _plot(self):
        self.canvas.shapes = []
        row = next((r for r in self._rows if r["symbol"] == self._selected), None)
        self.indicators.value = ""
        if row and self._snapshot["status"] == "ready":
            percentiles = row.get("indicators") or {}
            details = [f"{label} {percentiles[key]:.1f}" for key, label in _INDICATORS.items()
                       if key in percentiles]
            if details:
                self.indicators.value = "지표별 횡단면 백분위   " + "   ·   ".join(details)
        if not row or not row["chart"]:
            self.prices.value = "표시할 가격 기록이 없습니다."
            if row and row.get("price_as_of"):
                self.prices.value += f"  ·  마지막 체결 시각 {row['price_as_of']}"
            return
        closes = row["chart"]
        low, high = min(closes), max(closes)
        self.prices.value = (f"{row['symbol']}  ·  관측 가격 {len(closes)}개 ($)"
                             f"   최저 {low:,.2f}   최고 {high:,.2f}   최근 {closes[-1]:,.2f}")
        dates = row.get("chart_dates")
        if dates and len(dates) == len(closes):
            self.prices.value += f"   ·   차트 기간 {dates[0]} ~ {dates[-1]}"
        if row.get("price_as_of"):
            self.prices.value += f"   ·   마지막 체결 시각 {row['price_as_of']}"
        width = max(1, self._plot_width - 8)
        height = self.canvas.height - 8
        pal = active()
        path = []
        for i, close in enumerate(closes):
            x = 4 + width * i / max(1, len(closes) - 1)
            y = 4 + height * ((high - close) / (high - low) if high > low else 0.5)
            path.append(cv.Path.LineTo(x, y) if i else cv.Path.MoveTo(x, y))
        self.canvas.shapes = [
            cv.Path(path, paint=ft.Paint(style=ft.PaintingStyle.STROKE, stroke_width=2, color=pal.accent)),
            cv.Circle(x, y, radius=3, paint=ft.Paint(color=pal.accent)),
        ]


def build_chart_page(page: ft.Page) -> ft.Control:
    return ChartPage(page)
