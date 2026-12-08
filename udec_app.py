# nx_app.py - 연도변조사 통합 웹앱 (고양-은평선 선로 DXF + 건물/지하수 GIMS 연계 골격)
import io
import math
from typing import List, Tuple

import ezdxf
import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import streamlit as st
from pyproj import Transformer
from shapely.geometry import LineString, Point, Polygon

st.set_page_config(page_title="연도변조사 자동화 앱 (nx_app)", layout="wide")
st.title("연도변조사 선로·건물·지하수(GIMS) 통합 분석")


def parse_dxf_alignment(dxf_bytes: bytes, target_layers: List[str] | None = None) -> List[LineString]:
    """DXF 바이트에서 LINE/LWPOLYLINE/POLYLINE 엔티티를 추출하여 선형(LineString) 리스트로 변환"""
    doc = ezdxf.readfile(io.StringIO(dxf_bytes.decode("utf-8", errors="ignore")))
    msp = doc.modelspace()
    lines: List[LineString] = []

    for entity in msp:
        layer = entity.dxf.layer
        if target_layers and layer not in target_layers:
            continue

        etype = entity.dxftype()
        if etype == "LINE":
            s, e = entity.dxf.start, entity.dxf.end
            if (s.x, s.y) != (e.x, e.y):
                lines.append(LineString([(s.x, s.y), (e.x, e.y)]))
        elif etype == "LWPOLYLINE":
            pts = [(p[0], p[1]) for p in entity.get_points(format="xy")]
            if len(pts) >= 2:
                lines.append(LineString(pts))
        elif etype == "POLYLINE":
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in entity.vertices]
            if len(pts) >= 2:
                lines.append(LineString(pts))

    return lines


def transform_gdf_crs(gdf: gpd.GeoDataFrame, src_epsg: str, dst_epsg: str) -> gpd.GeoDataFrame:
    """좌표계 변환 (예: EPSG:5186 중부원점 -> EPSG:4326 WGS84 또는 SeaReal/GIMS 좌표계)"""
    if gdf.empty:
        return gdf
    gdf_copy = gdf.copy()
    gdf_copy.set_crs(src_epsg, allow_override=True, inplace=True)
    return gdf_copy.to_crs(dst_epsg)


def extract_buildings_in_buffer(
    lines: List[LineString],
    buildings_gdf: gpd.GeoDataFrame,
    buffer_m: float,
    work_crs: str = "EPSG:5186",
) -> gpd.GeoDataFrame:
    """선로 선형 기준 버퍼(m) 내 건물 폴리곤/중심점 추출 및 선로 최단거리 계산"""
    if not lines or buildings_gdf.empty:
        return gpd.GeoDataFrame()

    line_gdf = gpd.GeoDataFrame(geometry=lines, crs=work_crs)
    buffer_geom = line_gdf.union_all().buffer(buffer_m)

    b_work = buildings_gdf.to_crs(work_crs).copy()
    mask = b_work.geometry.intersects(buffer_geom)
    selected = b_work[mask].copy()

    if selected.empty:
        return selected

    line_union = line_gdf.union_all()
    selected["dist_to_track_m"] = selected.geometry.distance(line_union).round(2)
    return selected.sort_values("dist_to_track_m").reset_index(drop=True)


def select_gims_stations(
    stations_df: pd.DataFrame,
    ref_point_xy: Tuple[float, float],
    work_crs: str = "EPSG:5186",
    n_national: int = 1,
    n_auxiliary: int = 3,
) -> pd.DataFrame:
    """
    stations_df 컬럼 예시: ['station_id', 'station_name', 'network_type', 'x', 'y']
    network_type 값 예시: '국가관측망', '보조관측망'
    """
    if stations_df.empty:
        return pd.DataFrame()

    ref_pt = Point(ref_point_xy[0], ref_point_xy[1])
    df = stations_df.copy()
    df["dist_m"] = df.apply(
        lambda r: ref_pt.distance(Point(float(r["x"]), float(r["y"]))), axis=1
    )

    nat = df[df["network_type"].str.contains("국가", na=False)].nsmallest(n_national, "dist_m").copy()
    nat["role"] = "최인접 국가관측망"

    aux = df[df["network_type"].str.contains("보조", na=False)].nsmallest(n_auxiliary, "dist_m").copy()
    aux["role"] = "인접 보조관측망"

    combined = pd.concat([nat, aux], ignore_index=True)
    combined["dist_m"] = combined["dist_m"].round(1)
    return combined


def plot_3yr_water_level(wl_df: pd.DataFrame) -> plt.Figure:
    """
    wl_df 컬럼 예시: ['date', 'station_name', 'water_level_el']
    """
    fig, ax = plt.subplots(figsize=(9, 4))
    for st_name, grp in wl_df.groupby("station_name"):
        grp_sorted = grp.sort_values("date")
        ax.plot(grp_sorted["date"], grp_sorted["water_level_el"], label=st_name, linewidth=1.5)
    ax.set_title("3개년 지하수위 변동 추이 (GIMS)")
    ax.set_xlabel("일자")
    ax.set_ylabel("수위 (EL.m)")
    ax.legend(loc="best", fontsize=8)
    ax.grid(True, linestyle="--", alpha=0.4)
    fig.tight_layout()
    return fig


def build_excel_report(buildings_df: pd.DataFrame, stations_df: pd.DataFrame, wl_df: pd.DataFrame) -> bytes:
    """연도변조사 집계표 및 GIMS 관측망·수위 데이터를 다중 시트 엑셀(.xlsx)로 생성"""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        if not buildings_df.empty:
            export_b = buildings_df.drop(columns=["geometry"], errors="ignore")
            export_b.to_excel(writer, sheet_name="버퍼내_건물현황", index=False)
        if not stations_df.empty:
            stations_df.to_excel(writer, sheet_name="선정_관측망", index=False)
        if not wl_df.empty:
            wl_df.to_excel(writer, sheet_name="3개년_지하수위", index=False)
    return output.getvalue()


# --- UI ---
with st.sidebar:
    st.header("입력 및 분석 설정")
    dxf_file = st.file_uploader("선로 DXF 파일 업로드", type=["dxf"])
    src_epsg = st.selectbox("DXF 원본 좌표계", ["EPSG:5186", "EPSG:5185", "EPSG:5187", "EPSG:5179"], index=0)
    buffer_m = st.slider("조사 버퍼 반경 (m)", min_value=10, max_value=200, value=50, step=5)
    bldg_file = st.file_uploader("건물/SeaReal 데이터 (GeoJSON / Shapefile zip / CSV)", type=["geojson", "zip", "csv"])
    gims_file = st.file_uploader("GIMS 관측망 목록 CSV (station_id, station_name, network_type, x, y)", type=["csv"])
    wl_file = st.file_uploader("GIMS 3개년 수위 CSV (date, station_name, water_level_el)", type=["csv"])

if dxf_file is not None:
    lines = parse_dxf_alignment(dxf_file.getvalue())
    st.success(f"추출된 선형 세그먼트 수: {len(lines)}개")

    if lines:
        centroid = LineString([p for ln in lines for p in ln.coords]).centroid
        ref_xy = (centroid.x, centroid.y)

        buildings_gdf = gpd.GeoDataFrame()
        if bldg_file is not None:
            if bldg_file.name.endswith(".csv"):
                bdf = pd.read_csv(bldg_file)
                if {"x", "y"}.issubset(bdf.columns):
                    buildings_gdf = gpd.GeoDataFrame(
                        bdf, geometry=gpd.points_from_xy(bdf["x"], bdf["y"]), crs=src_epsg
                    )
            else:
                buildings_gdf = gpd.read_file(bldg_file)
                if buildings_gdf.crs is None:
                    buildings_gdf.set_crs(src_epsg, inplace=True)

        selected_b = extract_buildings_in_buffer(lines, buildings_gdf, buffer_m=buffer_m, work_crs=src_epsg)
        st.subheader(f"선로 기준 {buffer_m}m 버퍼 내 건물 ({len(selected_b)}건)")
        if not selected_b.empty:
            st.dataframe(selected_b.drop(columns=["geometry"], errors="ignore"), use_container_width=True)

        stations_selected = pd.DataFrame()
        if gims_file is not None:
            gdf_stations = pd.read_csv(gims_file)
            stations_selected = select_gims_stations(gdf_stations, ref_xy, work_crs=src_epsg)
            st.subheader("자동 선정 관측망 (국가 1곳 + 보조 3곳)")
            st.dataframe(stations_selected, use_container_width=True)

        wl_df = pd.DataFrame()
        if wl_file is not None:
            wl_df = pd.read_csv(wl_file)
            wl_df["date"] = pd.to_datetime(wl_df["date"])
            st.subheader("3개년 수위 변동 그래프")
            st.pyplot(plot_3yr_water_level(wl_df))

        xlsx_bytes = build_excel_report(selected_b, stations_selected, wl_df)
        st.download_button(
            label="연도변조사 결과 엑셀(.xlsx) 다운로드",
            data=xlsx_bytes,
            file_name="연도변조사_결과.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
else:
    st.info("좌측 사이드바에서 선로 DXF 파일을 업로드하면 버퍼 내 건물 및 GIMS 연계 분석이 시작됩니다.")
