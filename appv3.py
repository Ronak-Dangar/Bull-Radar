import streamlit as st
import re
import sqlite3
import pandas as pd
import plotly.express as px
from datetime import datetime, date, timedelta

# --- CONFIGURATION: DISTRICT -> CENTER MAPPING ---
DISTRICT_MAP = {
    "Patan": ["Adiya", "Melusan", "Madhutra", "Satnalpur", "Morwada"],
    "Kutch": ["Adesar", "Balasar", "Fatehgadh"],
    "Arvalli": ["Bayad", "Lalsar", "Desar"],
    "Banaskatha": ["Thara", "Tadav", "Sanval", "Bhatwad", "Kotarwada"],
    "Mehsana": ["Satalasana"],
    "Sabarkantha": ["Ilol", "Deshotar"]
}

DB_PATH = "bull_radar.db"
ALL_CENTERS = [c for centers in DISTRICT_MAP.values() for c in centers]


# --- HELPERS ---

def normalize_phone(value: str) -> str:
    """Normalize phone numbers only if value looks like a phone number.
    Strips +91/91 prefix and whitespace. Leaves display names untouched.
    """
    stripped = value.strip()
    if re.match(r'^\+?\d[\d\s\-]{6,}$', stripped):
        cleaned = re.sub(r'[\s\-]', '', stripped)
        if cleaned.startswith('+91') and len(cleaned) > 3:
            return cleaned[3:]
        if cleaned.startswith('91') and len(cleaned) == 12:
            return cleaned[2:]
        return cleaned
    return stripped


def decode_content(raw_bytes: bytes) -> str:
    """Decode WhatsApp export bytes trying multiple encodings."""
    for encoding in ('utf-8-sig', 'utf-8', 'latin-1', 'windows-1252'):
        try:
            return raw_bytes.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw_bytes.decode('latin-1', errors='replace')


# --- DATABASE SETUP ---

def init_db():
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS leads (
                        id TEXT PRIMARY KEY,
                        date_time DATETIME,
                        phone_number TEXT,
                        source_type TEXT,
                        added_by TEXT,
                        district TEXT,
                        center_name TEXT,
                        raw_text TEXT
                    )''')
        c.execute('''CREATE TABLE IF NOT EXISTS names_map (
                        phone_number TEXT PRIMARY KEY,
                        name TEXT
                    )''')
        # Indices for query performance
        c.execute("CREATE INDEX IF NOT EXISTS idx_leads_date ON leads (date_time)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_leads_district ON leads (district)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_leads_center ON leads (center_name)")
        conn.commit()
    finally:
        if conn:
            conn.close()


# --- PARSING LOGIC: CHAT FILES ---

def parse_chat_file(file_content, district, center_name):
    """Parse WhatsApp chat export and insert leads into DB.
    Returns (new_records, skipped_duplicates).
    """
    timestamp_regex = r"^(\d{1,2}/\d{1,2}/\d{2,4}),\s(\d{1,2}:\d{2}\s?[APap][Mm])"
    new_records = 0
    skipped = 0

    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        for line in file_content.split('\n'):
            line = line.strip()
            ts_match = re.match(timestamp_regex, line)
            if not ts_match:
                continue

            date_str, time_str = ts_match.groups()
            try:
                year_part = date_str.split('/')[-1]
                fmt = "%m/%d/%Y" if len(year_part) == 4 else "%m/%d/%y"
                full_ts = datetime.strptime(f"{date_str} {time_str}", f"{fmt} %I:%M %p")
                # Guard against strptime mapping 2-digit years into the 1900s
                if full_ts.year < 2000:
                    full_ts = full_ts.replace(year=full_ts.year + 100)
            except Exception:
                continue

            # 1. Organic Join
            if "joined using a group link" in line or "joined via invite link" in line:
                join_match = re.search(r"-\s(.*?)\sjoined", line)
                if join_match:
                    number = normalize_phone(join_match.group(1).strip())
                    unique_id = f"{full_ts}_{number}_{center_name}"
                    try:
                        c.execute("INSERT INTO leads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                  (unique_id, full_ts, number, "Organic (Link)", "Self",
                                   district, center_name, line))
                        new_records += 1
                    except sqlite3.IntegrityError:
                        skipped += 1

            # 2. Manual Add
            elif " added " in line:
                add_match = re.search(r"-\s(.*?)\sadded\s(.*)", line)
                if add_match:
                    supervisor = normalize_phone(add_match.group(1).strip())
                    # Use word-boundary aware split to avoid splitting names like "Alexander"
                    added_people = re.split(r',\s*|\s+and\s+', add_match.group(2).strip())
                    for person in added_people:
                        person = normalize_phone(person.strip())
                        if person:
                            unique_id = f"{full_ts}_{person}_{supervisor}_{center_name}"
                            try:
                                c.execute("INSERT INTO leads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                          (unique_id, full_ts, person, "Manual Add", supervisor,
                                           district, center_name, line))
                                new_records += 1
                            except sqlite3.IntegrityError:
                                skipped += 1

        conn.commit()
    finally:
        if conn:
            conn.close()

    return new_records, skipped


def delete_center_data(district, center_name):
    """Delete all leads for a given district + center. Returns deleted row count."""
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("DELETE FROM leads WHERE district = ? AND center_name = ?",
                  (district, center_name))
        deleted = c.rowcount
        conn.commit()
    finally:
        if conn:
            conn.close()
    return deleted


# --- PARSING LOGIC: NAMES CSV ---

def upload_names_csv(csv_file):
    """Parse and save supervisor name mappings from CSV.
    Returns (inserted_count, overwritten_count, message).
    """
    try:
        df = pd.read_csv(csv_file)
    except Exception as e:
        return 0, 0, f"Error reading CSV: {e}"

    df.columns = [col.lower().strip() for col in df.columns]
    if 'phone' not in df.columns or 'name' not in df.columns:
        return 0, 0, "Error: CSV must have 'Phone' and 'Name' columns."

    # Check which phones already exist (for overwrite warning)
    existing_phones = set()
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        existing_phones = set(
            pd.read_sql_query("SELECT phone_number FROM names_map", conn)['phone_number'].tolist()
        )
    except Exception:
        pass
    finally:
        if conn:
            conn.close()

    count = 0
    overwrite_count = 0
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        for _, row in df.iterrows():
            phone = normalize_phone(str(row['phone']).strip())
            name = str(row['name']).strip()
            if not phone or not name or name.lower() == 'nan':
                continue
            if phone in existing_phones:
                overwrite_count += 1
            try:
                c.execute("INSERT OR REPLACE INTO names_map VALUES (?, ?)", (phone, name))
                count += 1
            except Exception:
                pass
        conn.commit()
    finally:
        if conn:
            conn.close()

    return count, overwrite_count, "Success"


# --- DATA LOADER (CACHED) ---

@st.cache_data(ttl=60)
def load_data():
    """Load leads and name mappings from DB. Cached for 60 seconds."""
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        df = pd.read_sql_query("SELECT * FROM leads", conn)
        names_df = pd.read_sql_query("SELECT * FROM names_map", conn)
        last_row = pd.read_sql_query("SELECT MAX(date_time) AS last FROM leads", conn)
        last_updated = last_row.iloc[0]['last'] if not last_row.empty else None
        return df, names_df, last_updated
    except Exception:
        return pd.DataFrame(), pd.DataFrame(), None
    finally:
        if conn:
            conn.close()


# =============================================================================
# MAIN APP UI
# =============================================================================

st.set_page_config(page_title="Bull Radar", layout="wide", initial_sidebar_state="expanded")

st.markdown("""
    <style>
    .main { background-color: #FFFFFF; }
    h1, h2, h3 { color: #2C3E50; }
    .stMetric { background-color: #F0F2F6; padding: 15px; border-radius: 10px; }
    </style>
    """, unsafe_allow_html=True)

init_db()

# SIDEBAR NAVIGATION
st.sidebar.image("https://cdn-icons-png.flaticon.com/512/2504/2504936.png", width=50)
st.sidebar.title("Bull Radar 🎯")
page = st.sidebar.radio("Navigation", ["Dashboard", "Upload Chat Data", "Map Names (Settings)"])


# =============================================================================
# PAGE 1: UPLOAD CHAT DATA
# =============================================================================

if page == "Upload Chat Data":
    st.header("📂 Upload Center Data")

    col1, col2 = st.columns(2)
    with col1:
        s_district = st.selectbox("1. Select District:", list(DISTRICT_MAP.keys()))
    with col2:
        s_center = st.selectbox("2. Select Center:", DISTRICT_MAP[s_district])

    uploaded_files = st.file_uploader(
        f"Upload Chat Export(s) for **{s_center}** (supports multiple files)",
        type="txt",
        accept_multiple_files=True
    )

    if uploaded_files and st.button("▶️ Process Data", type="primary"):
        total_new = 0
        total_skipped = 0
        for uploaded_file in uploaded_files:
            with st.spinner(f"Analyzing {uploaded_file.name}..."):
                content = decode_content(uploaded_file.read())
                new_count, skip_count = parse_chat_file(content, s_district, s_center)
            total_new += new_count
            total_skipped += skip_count

        if total_new > 0:
            st.success(
                f"✅ Captured **{total_new}** new leads for **{s_center}** "
                f"({total_skipped} duplicate(s) skipped)"
            )
        elif total_skipped > 0:
            st.warning(f"⚠️ All {total_skipped} records already exist in the database.")
        else:
            st.warning("⚠️ No valid farmer addition events found in the uploaded file(s).")

        load_data.clear()

    # --- RESET CENTER DATA ---
    st.divider()
    st.subheader("🗑️ Reset Center Data")
    st.caption("Delete all records for a specific center so you can re-upload corrected data.")

    del_col1, del_col2 = st.columns(2)
    with del_col1:
        del_district = st.selectbox("District:", list(DISTRICT_MAP.keys()), key="del_dist")
    with del_col2:
        del_center = st.selectbox("Center:", DISTRICT_MAP[del_district], key="del_cent")

    confirm_key = f"confirm_delete_{del_district}_{del_center}"
    confirm = st.checkbox(f"I confirm deleting all data for **{del_center}**", key=confirm_key)
    if st.button("🗑️ Delete Center Data", type="secondary", disabled=not confirm):
        deleted = delete_center_data(del_district, del_center)
        st.success(f"✅ Deleted **{deleted}** records for **{del_center}**.")
        load_data.clear()


# =============================================================================
# PAGE 2: MAP NAMES (SETTINGS)
# =============================================================================

elif page == "Map Names (Settings)":
    st.header("👤 Supervisor Name Mapping")
    st.info("Upload a CSV with two columns: `Phone` and `Name`. "
            "Phone numbers in the dashboard will be replaced with supervisor names.")

    # CSV Template Download
    template_csv = "Phone,Name\n9876543210,Ramesh Patel\n9123456789,Suresh Shah"
    st.download_button(
        "📥 Download CSV Template",
        data=template_csv,
        file_name="names_template.csv",
        mime="text/csv"
    )

    name_file = st.file_uploader("Upload Names CSV", type="csv")
    if name_file:
        count, overwrite_count, msg = upload_names_csv(name_file)
        if msg == "Success":
            if overwrite_count > 0:
                st.success(
                    f"✅ Mapped **{count}** phone numbers "
                    f"(**{overwrite_count}** existing mapping(s) overwritten)."
                )
            else:
                st.success(f"✅ Successfully mapped **{count}** phone numbers to names!")
        else:
            st.error(msg)
        load_data.clear()

    # Show current mappings
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        mapping_df = pd.read_sql_query("SELECT * FROM names_map", conn)
    except Exception:
        mapping_df = pd.DataFrame()
    finally:
        if conn:
            conn.close()

    if not mapping_df.empty:
        st.subheader("Current Mappings")
        st.dataframe(mapping_df, hide_index=True, use_container_width=True)


# =============================================================================
# PAGE 3: DASHBOARD
# =============================================================================

elif page == "Dashboard":
    st.title("📊 Bull Radar Analytics")

    df, names_df, last_updated = load_data()

    if last_updated:
        st.caption(f"Data last updated: {last_updated}")

    if not df.empty:
        df['date_time'] = pd.to_datetime(df['date_time'])
        df['date_only'] = df['date_time'].dt.date

        # Merge: replace phone numbers with supervisor names
        if not names_df.empty:
            mapping_dict = dict(zip(names_df.phone_number, names_df.name))
            df['added_by_name'] = df['added_by'].map(mapping_dict).fillna(df['added_by'])
        else:
            df['added_by_name'] = df['added_by']

        # --- SIDEBAR FILTERS ---
        st.sidebar.divider()
        st.sidebar.header("🔍 Filters")

        min_date = df['date_only'].min()
        max_date = df['date_only'].max()
        date_range = st.sidebar.date_input("Select Date Range", [min_date, max_date])

        if len(date_range) == 2:
            start_date, end_date = date_range
            df = df[(df['date_only'] >= start_date) & (df['date_only'] <= end_date)]
        elif len(date_range) == 1:
            st.sidebar.warning("Please select an end date to apply the filter.")

        sel_dist = st.sidebar.selectbox("Filter District", ["All"] + sorted(df['district'].unique().tolist()))
        if sel_dist != "All":
            df = df[df['district'] == sel_dist]

        sel_cent = st.sidebar.selectbox("Filter Center", ["All"] + sorted(df['center_name'].unique().tolist()))
        if sel_cent != "All":
            df = df[df['center_name'] == sel_cent]

        # --- KPI ROW ---
        kpi1, kpi2, kpi3, kpi4 = st.columns(4)
        kpi1.metric("Total Farmers", len(df))
        kpi2.metric("Organic Joins", len(df[df['source_type'] == "Organic (Link)"]))
        kpi3.metric("Manual Adds", len(df[df['source_type'] == "Manual Add"]))

        if not df.empty:
            vc = df['date_only'].value_counts()
            if not vc.empty:
                kpi4.metric("Peak Growth Day", str(vc.idxmax()))

        st.divider()

        # --- CHART GRANULARITY TOGGLE ---
        granularity = st.radio(
            "Chart Granularity", ["Daily", "Weekly", "Monthly"],
            horizontal=True, key="granularity"
        )
        if granularity == "Weekly":
            df['period'] = df['date_time'].dt.to_period('W').apply(lambda r: r.start_time.date())
        elif granularity == "Monthly":
            df['period'] = df['date_time'].dt.to_period('M').apply(lambda r: r.start_time.date())
        else:
            df['period'] = df['date_only']

        # --- CHARTS ---
        col_left, col_right = st.columns(2)

        with col_left:
            st.subheader("📈 Organic vs Manual Trend")
            timeline = df.groupby(['period', 'source_type']).size().reset_index(name='Count')
            fig_time = px.line(
                timeline, x='period', y='Count', color='source_type',
                markers=True, color_discrete_sequence=['#2ecc71', '#e74c3c']
            )
            fig_time.update_layout(xaxis_title="Date", yaxis_title="Farmers Joined")
            st.plotly_chart(fig_time, use_container_width=True)

        with col_right:
            st.subheader("📍 Center Performance")
            center_perf = df.groupby('center_name')['source_type'].value_counts().unstack().fillna(0)
            fig_bar = px.bar(center_perf, barmode='stack',
                             color_discrete_sequence=['#e74c3c', '#2ecc71'])
            st.plotly_chart(fig_bar, use_container_width=True)

        st.divider()

        # --- CENTER WEEKLY COMPARISON TABLE ---
        st.subheader("📊 Center Weekly Comparison")
        df['week'] = df['date_time'].dt.to_period('W').apply(lambda r: str(r.start_time.date()))
        center_weekly = df.groupby(['center_name', 'week']).size().unstack(fill_value=0)
        st.dataframe(center_weekly, use_container_width=True)

        # --- INACTIVE CENTERS ALERT ---
        cutoff = date.today() - timedelta(days=7)
        active_centers = set(df[df['date_only'] >= cutoff]['center_name'].unique())
        inactive = sorted([c for c in ALL_CENTERS if c not in active_centers])
        if inactive:
            with st.expander(f"⚠️ {len(inactive)} Center(s) with no activity in the last 7 days"):
                st.write(", ".join(inactive))

        st.divider()

        # --- SUPERVISOR LEADERBOARD ---
        st.subheader("🏆 Top Supervisors (Manual Additions)")

        manual_df = df[df['source_type'] == "Manual Add"]
        if not manual_df.empty:
            search_query = st.text_input("🔍 Search supervisor name", placeholder="Type to filter...")

            sup_stats = (
                manual_df.groupby(['added_by_name', 'center_name'])
                .size()
                .reset_index(name='Farmers Added')
                .sort_values('Farmers Added', ascending=False)
            )

            if search_query:
                sup_stats = sup_stats[
                    sup_stats['added_by_name'].str.contains(search_query, case=False, na=False)
                ]

            fig_sup = px.bar(
                sup_stats.head(15),
                x='Farmers Added', y='added_by_name', color='center_name',
                orientation='h', title="Top 15 Supervisors", text_auto=True
            )
            fig_sup.update_layout(yaxis_title="Supervisor Name")
            st.plotly_chart(fig_sup, use_container_width=True)

            with st.expander("View Detailed Data Table"):
                st.dataframe(
                    manual_df[['date_time', 'phone_number', 'added_by_name', 'center_name', 'raw_text']],
                    use_container_width=True
                )
        else:
            st.info("No manual additions in this filtered view.")

        st.divider()

        # --- EXPORT ---
        st.subheader("📥 Export Data")
        export_df = df.drop(columns=['period', 'week', 'date_only', 'added_by_name'], errors='ignore')
        st.download_button(
            label="⬇️ Download Filtered Data as CSV",
            data=export_df.to_csv(index=False),
            file_name=f"bull_radar_export_{date.today()}.csv",
            mime="text/csv"
        )

    else:
        st.info("👋 Welcome to Bull Radar! Go to 'Upload Chat Data' to import your first file.")
