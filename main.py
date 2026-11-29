"""TRADEGEN — Toss chart monitor and cross-sectional research dashboard."""
import flet as ft

from ui.chart_engine_page import build_chart_page


def main(page: ft.Page) -> None:
    page.title = "TRADEGEN · 차트 엔진"
    page.add(build_chart_page(page))


if __name__ == "__main__":
    ft.run(main, assets_dir="assets")
