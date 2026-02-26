import io
import os

import pandas as pd
import plotly.express as px
import streamlit as st
from dotenv import load_dotenv

from categorizer import categorize_and_save
from csv_handler import auto_detect_columns, parse_csv_file, process_transactions
from database import (
    get_all_merchants,
    get_export_data,
    get_low_confidence_merchants,
    get_summary_stats,
    get_transactions,
    init_db,
    set_merchant_tax_status,
    set_transaction_tax_status,
    update_merchant_notes,
)

load_dotenv()
init_db()

st.set_page_config(
    page_title="Bank Tax Analyzer",
    page_icon="💳",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Sidebar ──────────────────────────────────────────────────────────────────

with st.sidebar:
    st.title("💳 Bank Tax Analyzer")
    st.caption("Import → Categorize → Tag → Export")
    st.divider()

    page = st.radio(
        "nav",
        ["📤  Upload", "🏪  Merchants", "💳  Transactions", "📊  Summary & Export"],
        label_visibility="collapsed",
    )

    st.divider()
    with st.expander("⚙️  Settings"):
        api_key_input = st.text_input(
            "Anthropic API Key",
            value=os.getenv("ANTHROPIC_API_KEY", ""),
            type="password",
            help="Get a key at console.anthropic.com  —  only Claude Haiku is used (very low cost)",
        )
        if api_key_input:
            os.environ["ANTHROPIC_API_KEY"] = api_key_input

    # Live counters in sidebar
    st.divider()
    stats = get_summary_stats()
    st.metric("Total transactions", stats["total_transactions"])
    st.metric("Tax deductible",
              f"${stats['tax_deductible_total']:,.2f}",
              f"of ${stats['total_spend']:,.2f} spend")
    if stats["low_confidence_count"]:
        st.warning(f"⚠️ {stats['low_confidence_count']} merchants need review")
    if stats["unset_tax_transactions"]:
        st.info(f"ℹ️ {stats['unset_tax_transactions']} transactions untagged")


# ── Helpers ──────────────────────────────────────────────────────────────────

def _tax_badge(val):
    if val == 1:
        return "✅ Yes"
    if val == 0:
        return "❌ No"
    return "❓ Unset"


def _confidence_bar(score):
    pct = int((score or 0) * 100)
    colour = "#4CAF50" if pct >= 70 else "#FF9800" if pct >= 40 else "#f44336"
    return f'<div style="background:{colour};width:{pct}%;height:8px;border-radius:4px"></div>'


# ── Page: Upload ─────────────────────────────────────────────────────────────

def page_upload():
    st.header("📤 Upload Bank Statement")

    uploaded = st.file_uploader(
        "Choose a CSV file exported from your bank",
        type="csv",
        help="Most Australian banks (CBA, ANZ, NAB, Westpac, etc.) can export CSV from internet banking.",
    )

    if not uploaded:
        st.info("Upload a CSV to get started. Your data is stored locally — nothing leaves your machine except merchant names sent to Claude for categorization.")
        return

    try:
        df = parse_csv_file(uploaded)
    except Exception as e:
        st.error(f"Could not read CSV: {e}")
        return

    st.success(f"Read {len(df)} rows and {len(df.columns)} columns.")

    with st.expander("Preview raw data", expanded=False):
        st.dataframe(df.head(10), use_container_width=True)

    st.subheader("Column Mapping")
    st.caption("We've tried to auto-detect your columns. Correct any that are wrong.")

    detected = auto_detect_columns(df)
    col_options = ["(not present)"] + list(df.columns)

    def pick(label, key, detected_val, help_text=""):
        default = detected_val if detected_val in df.columns else "(not present)"
        idx = col_options.index(default)
        return st.selectbox(label, col_options, index=idx, key=key, help=help_text)

    c1, c2 = st.columns(2)
    with c1:
        date_col = pick("Date column", "col_date", detected["date"],
                        "The column containing transaction dates")
        desc_col = pick("Description column", "col_desc", detected["description"],
                        "The merchant / narrative column")
    with c2:
        amt_col  = pick("Amount column (single)", "col_amt", detected["amount"],
                        "Use this if debits are negative and credits are positive")
        deb_col  = pick("Debit column (separate)", "col_deb", detected["debit"],
                        "Use if your bank has separate debit and credit columns")
        cre_col  = pick("Credit column (separate)", "col_cre", detected["credit"],
                        "Use if your bank has separate debit and credit columns")

    mapping = {
        "date":        date_col  if date_col  != "(not present)" else None,
        "description": desc_col  if desc_col  != "(not present)" else None,
        "amount":      amt_col   if amt_col   != "(not present)" else None,
        "debit":       deb_col   if deb_col   != "(not present)" else None,
        "credit":      cre_col   if cre_col   != "(not present)" else None,
    }

    st.divider()
    col_a, col_b = st.columns([1, 3])

    with col_a:
        import_btn = st.button("Import Transactions", type="primary", use_container_width=True)

    if import_btn:
        if not mapping["date"] or not mapping["description"]:
            st.error("Date and description columns are required.")
        elif not mapping["amount"] and not mapping["debit"] and not mapping["credit"]:
            st.error("At least one amount column is required.")
        else:
            try:
                from database import insert_transactions as db_insert
                transactions, skipped = process_transactions(df, mapping, uploaded.name)
                inserted = db_insert(transactions)
                st.success(f"Imported **{inserted}** new transactions. "
                           f"({len(transactions) - inserted} duplicates skipped, "
                           f"{skipped} rows ignored)")

                # Offer to categorize immediately
                if inserted > 0:
                    st.info("New merchants detected. Run AI categorization below.")
            except Exception as e:
                st.error(f"Import failed: {e}")

    st.divider()
    st.subheader("AI Categorization")
    st.write("Send uncategorized merchant names to Claude to identify businesses and suggest tax deductions.")

    if not os.getenv("ANTHROPIC_API_KEY"):
        st.warning("Add your Anthropic API key in ⚙️ Settings (sidebar) before categorizing.")
    else:
        cat_btn = st.button("🤖  Categorize New Merchants", use_container_width=False)
        if cat_btn:
            with st.spinner("Asking Claude to categorize merchants… (may take a few seconds)"):
                try:
                    result = categorize_and_save(api_key=os.getenv("ANTHROPIC_API_KEY"))
                    if result["categorized"] == 0:
                        st.info("No new merchants to categorize.")
                    else:
                        st.success(
                            f"Categorized **{result['categorized']}** merchants. "
                            f"{result['low_confidence']} flagged as low confidence → review in 🏪 Merchants."
                        )
                        if result["errors"]:
                            st.warning(f"{result['errors']} merchants could not be categorized.")
                except Exception as e:
                    st.error(f"Categorization failed: {e}")


# ── Page: Merchants ───────────────────────────────────────────────────────────

def page_merchants():
    st.header("🏪 Merchants")
    st.caption("Set tax deductibility per merchant — all linked transactions update automatically.")

    merchants = get_all_merchants()
    if not merchants:
        st.info("No merchants yet. Upload a bank statement first.")
        return

    # Tabs: Needs Review | All
    low_conf = [m for m in merchants if m["low_confidence"] and not m["user_confirmed"]]
    tab_labels = [f"⚠️  Needs Review ({len(low_conf)})", f"All Merchants ({len(merchants)})"]
    tab1, tab2 = st.tabs(tab_labels)

    def render_merchant_table(merchant_list):
        for m in merchant_list:
            name    = m["clean_name"] or m["key"]
            cat     = m["category"] or "Uncategorized"
            btype   = m["business_type"] or ""
            conf    = m["confidence_score"] or 0
            tax     = m["tax_deductible"]
            count   = m["transaction_count"]
            spend   = m["total_spend"]
            conf_pct = int(conf * 100)

            with st.expander(
                f"**{name}**  ·  {cat}  ·  "
                f"${spend:,.2f} ({count} txn)  ·  "
                f"{_tax_badge(tax)}",
                expanded=False,
            ):
                col1, col2 = st.columns([2, 1])
                with col1:
                    st.write(f"**Business type:** {btype}")
                    st.write(f"**Raw key:** `{m['key']}`")
                    conf_colour = "green" if conf_pct >= 70 else "orange" if conf_pct >= 40 else "red"
                    st.markdown(
                        f"**AI confidence:** :{conf_colour}[{conf_pct}%]"
                        + (" ⚠️ Low — please verify" if m["low_confidence"] else "")
                    )
                    notes_key = f"notes_{m['key']}"
                    current_notes = m.get("notes") or ""
                    new_notes = st.text_input("Notes", value=current_notes, key=notes_key)
                    if new_notes != current_notes:
                        update_merchant_notes(m["key"], new_notes)

                with col2:
                    st.write("**Tax deductible?**")
                    b1, b2, b3 = st.columns(3)
                    with b1:
                        if st.button("✅ Yes", key=f"y_{m['key']}", use_container_width=True):
                            set_merchant_tax_status(m["key"], 1)
                            st.rerun()
                    with b2:
                        if st.button("❌ No", key=f"n_{m['key']}", use_container_width=True):
                            set_merchant_tax_status(m["key"], 0)
                            st.rerun()
                    with b3:
                        if st.button("❓ Unset", key=f"u_{m['key']}", use_container_width=True):
                            set_merchant_tax_status(m["key"], None, user_confirmed=False)
                            st.rerun()

    with tab1:
        if not low_conf:
            st.success("No merchants need review.")
        else:
            st.info("These merchants were categorized with low AI confidence. Please confirm or correct them.")
            render_merchant_table(low_conf)

    with tab2:
        # Quick filter
        search = st.text_input("Filter merchants", placeholder="Type to filter…", key="merchant_search")
        filtered = [m for m in merchants
                    if search.lower() in (m["clean_name"] or m["key"]).lower()
                    or search.lower() in (m["category"] or "").lower()] if search else merchants
        render_merchant_table(filtered)


# ── Page: Transactions ────────────────────────────────────────────────────────

def page_transactions():
    st.header("💳 Transactions")

    # ── Filters ──
    with st.expander("Filters", expanded=True):
        fc1, fc2, fc3 = st.columns(3)
        with fc1:
            tax_filter = st.selectbox(
                "Tax status",
                ["All", "Yes", "No", "Unset"],
                key="tf_tax",
            )
        with fc2:
            debit_only = st.checkbox("Debits only (exclude income/refunds)", value=True, key="tf_debit")
        with fc3:
            date_range = st.date_input("Date range", value=[], key="tf_dates")

    filters = {"debit_only": debit_only}
    if tax_filter == "Yes":   filters["tax_status"] = "yes"
    elif tax_filter == "No":  filters["tax_status"] = "no"
    elif tax_filter == "Unset": filters["tax_status"] = "unset"

    if isinstance(date_range, (list, tuple)):
        if len(date_range) >= 1:
            filters["date_from"] = str(date_range[0])
        if len(date_range) >= 2:
            filters["date_to"] = str(date_range[1])

    txns = get_transactions(filters)

    if not txns:
        st.info("No transactions match the current filters.")
        return

    st.caption(f"Showing {len(txns)} transactions")

    # Build display DataFrame
    rows = []
    for t in txns:
        rows.append({
            "ID":          t["id"],
            "Date":        t["date"],
            "Merchant":    t["merchant_name"] or t["merchant_key"],
            "Category":    t["category"] or "Uncategorized",
            "Amount":      t["amount"],
            "Tax?":        _tax_badge(t["tax_deductible"]),
            "AI conf":     f"{int((t['confidence_score'] or 0)*100)}%",
            "⚠️":           "⚠️" if t["low_confidence"] and not t["user_confirmed"] else "",
            "Notes":       t["notes"] or "",
        })

    df_display = pd.DataFrame(rows)

    # Render table with selection for inline editing
    selected = st.dataframe(
        df_display.drop(columns=["ID"]),
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
    )

    # Inline editor for selected row
    sel_rows = selected.selection.rows if selected.selection else []
    if sel_rows:
        idx = sel_rows[0]
        txn = txns[idx]
        st.divider()
        st.subheader(f"Edit: {txn['merchant_name'] or txn['merchant_key']}")
        ec1, ec2 = st.columns(2)
        with ec1:
            st.write(f"**Date:** {txn['date']}")
            st.write(f"**Amount:** ${txn['amount']:,.2f}")
            st.write(f"**Raw description:** {txn['raw_description']}")
        with ec2:
            current = {1: "Yes", 0: "No"}.get(txn["tax_deductible"], "Unset")
            new_status = st.radio(
                "Tax deductible (this transaction only)",
                ["Yes", "No", "Unset"],
                index=["Yes", "No", "Unset"].index(current),
                horizontal=True,
                key=f"edit_tax_{txn['id']}",
            )
            if st.button("Save override", key=f"save_{txn['id']}"):
                val = {"Yes": 1, "No": 0, "Unset": None}[new_status]
                set_transaction_tax_status(txn["id"], val)
                st.success("Saved.")
                st.rerun()
        st.caption("Note: overriding a single transaction won't affect the merchant-level setting.")


# ── Page: Summary & Export ────────────────────────────────────────────────────

def page_summary():
    st.header("📊 Summary & Export")

    stats = get_summary_stats()

    # KPI row
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Total transactions", stats["total_transactions"])
    k2.metric("Total spend", f"${stats['total_spend']:,.2f}")
    k3.metric("Tax deductible", f"${stats['tax_deductible_total']:,.2f}")
    deductible_pct = (
        stats["tax_deductible_total"] / stats["total_spend"] * 100
        if stats["total_spend"] else 0
    )
    k4.metric("Deductible %", f"{deductible_pct:.1f}%")

    if stats["unset_tax_transactions"]:
        st.warning(
            f"⚠️ {stats['unset_tax_transactions']} transactions still have no tax status set. "
            "Go to 🏪 Merchants to tag them."
        )

    st.divider()

    if not stats["by_category"]:
        st.info("No data yet.")
        return

    cat_df = pd.DataFrame(stats["by_category"])

    col1, col2 = st.columns(2)

    with col1:
        st.subheader("Spend by Category")
        fig = px.bar(
            cat_df, x="total", y="category", orientation="h",
            labels={"total": "Amount ($)", "category": ""},
            color="total", color_continuous_scale="Blues",
        )
        fig.update_layout(showlegend=False, coloraxis_showscale=False,
                          margin=dict(l=0, r=0, t=20, b=0))
        st.plotly_chart(fig, use_container_width=True)

    with col2:
        st.subheader("Tax Deductible vs Other")
        pie_data = pd.DataFrame({
            "label": ["Tax Deductible", "Not Deductible / Unset"],
            "value": [
                stats["tax_deductible_total"],
                stats["total_spend"] - stats["tax_deductible_total"],
            ],
        })
        fig2 = px.pie(pie_data, values="value", names="label",
                      color_discrete_sequence=["#4CAF50", "#9E9E9E"])
        fig2.update_layout(margin=dict(l=0, r=0, t=20, b=0))
        st.plotly_chart(fig2, use_container_width=True)

    st.subheader("Category Breakdown")
    cat_display = cat_df.copy()
    cat_display.columns = ["Category", "Transactions", "Total Spend ($)", "Tax Deductible ($)"]
    cat_display["Total Spend ($)"] = cat_display["Total Spend ($)"].map("${:,.2f}".format)
    cat_display["Tax Deductible ($)"] = cat_display["Tax Deductible ($)"].map("${:,.2f}".format)
    st.dataframe(cat_display, use_container_width=True, hide_index=True)

    st.divider()
    st.subheader("Export for Tax Agent")
    st.write("Downloads a CSV with all transactions, merchant names, categories, and tax status.")

    col_a, col_b = st.columns([1, 4])
    with col_a:
        export_filter = st.selectbox(
            "Include",
            ["All transactions", "Tax deductible only"],
            key="export_filter",
        )

    export_data = get_export_data()
    if export_filter == "Tax deductible only":
        export_data = [r for r in export_data if r["Tax Deductible"] == "Yes"]

    if export_data:
        export_df = pd.DataFrame(export_data)
        csv_bytes = export_df.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="⬇️  Download CSV",
            data=csv_bytes,
            file_name="tax_transactions.csv",
            mime="text/csv",
            type="primary",
        )
        st.caption(f"{len(export_data)} rows will be exported.")
    else:
        st.info("No transactions match the export filter.")


# ── Router ────────────────────────────────────────────────────────────────────

if "Upload" in page:
    page_upload()
elif "Merchants" in page:
    page_merchants()
elif "Transactions" in page:
    page_transactions()
elif "Summary" in page:
    page_summary()
