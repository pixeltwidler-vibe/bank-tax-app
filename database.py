import sqlite3
from contextlib import contextmanager
from datetime import datetime

DB_PATH = "bank_transactions.db"


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS merchants (
                key TEXT PRIMARY KEY,
                clean_name TEXT,
                category TEXT,
                business_type TEXT,
                tax_deductible INTEGER DEFAULT NULL,
                user_confirmed INTEGER DEFAULT 0,
                confidence_score REAL DEFAULT 0.0,
                low_confidence INTEGER DEFAULT 0,
                notes TEXT,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                raw_description TEXT NOT NULL,
                merchant_key TEXT,
                amount REAL NOT NULL,
                is_debit INTEGER DEFAULT 1,
                tax_deductible INTEGER DEFAULT NULL,
                user_override INTEGER DEFAULT 0,
                notes TEXT,
                source_file TEXT,
                imported_at TEXT,
                UNIQUE(date, raw_description, amount, is_debit),
                FOREIGN KEY (merchant_key) REFERENCES merchants(key)
            );

            CREATE INDEX IF NOT EXISTS idx_transactions_merchant
                ON transactions(merchant_key);

            CREATE INDEX IF NOT EXISTS idx_transactions_date
                ON transactions(date);
        """)


# ── Merchant operations ──────────────────────────────────────────────────────

def get_all_merchants():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT m.*,
                   COUNT(t.id) as transaction_count,
                   COALESCE(SUM(CASE WHEN t.is_debit=1 THEN t.amount ELSE 0 END), 0) as total_spend
            FROM merchants m
            LEFT JOIN transactions t ON t.merchant_key = m.key
            GROUP BY m.key
            ORDER BY total_spend DESC
        """).fetchall()
        return [dict(r) for r in rows]


def get_uncategorized_merchants():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM merchants WHERE category IS NULL ORDER BY key"
        ).fetchall()
        return [dict(r) for r in rows]


def get_low_confidence_merchants():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM merchants WHERE low_confidence=1 AND user_confirmed=0 ORDER BY key"
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_merchant(key, clean_name=None, category=None, business_type=None,
                    tax_deductible=None, confidence_score=None, low_confidence=None):
    with get_db() as conn:
        now = datetime.now().isoformat()
        existing = conn.execute(
            "SELECT key FROM merchants WHERE key=?", (key,)
        ).fetchone()

        if existing:
            fields, values = [], []
            if clean_name is not None:
                fields.append("clean_name=?"); values.append(clean_name)
            if category is not None:
                fields.append("category=?"); values.append(category)
            if business_type is not None:
                fields.append("business_type=?"); values.append(business_type)
            if tax_deductible is not None:
                fields.append("tax_deductible=?"); values.append(tax_deductible)
            if confidence_score is not None:
                fields.append("confidence_score=?"); values.append(confidence_score)
            if low_confidence is not None:
                fields.append("low_confidence=?"); values.append(low_confidence)
            fields.append("updated_at=?"); values.append(now)
            values.append(key)
            conn.execute(
                f"UPDATE merchants SET {', '.join(fields)} WHERE key=?", values
            )
        else:
            conn.execute(
                """INSERT INTO merchants
                       (key, clean_name, category, business_type, tax_deductible,
                        confidence_score, low_confidence, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (key, clean_name, category, business_type, tax_deductible,
                 confidence_score or 0.0, low_confidence or 0, now)
            )


def set_merchant_tax_status(key, tax_deductible, user_confirmed=True):
    """Set tax status on merchant and cascade to all non-overridden transactions."""
    with get_db() as conn:
        now = datetime.now().isoformat()
        conn.execute(
            "UPDATE merchants SET tax_deductible=?, user_confirmed=?, updated_at=? WHERE key=?",
            (tax_deductible, 1 if user_confirmed else 0, now, key)
        )
        conn.execute(
            """UPDATE transactions SET tax_deductible=?
               WHERE merchant_key=? AND user_override=0""",
            (tax_deductible, key)
        )


def update_merchant_notes(key, notes):
    with get_db() as conn:
        conn.execute(
            "UPDATE merchants SET notes=?, updated_at=? WHERE key=?",
            (notes, datetime.now().isoformat(), key)
        )


# ── Transaction operations ───────────────────────────────────────────────────

def insert_transactions(transactions):
    """Insert list of transaction dicts. Returns count of newly inserted rows."""
    inserted = 0
    with get_db() as conn:
        for t in transactions:
            # Ensure merchant row exists
            conn.execute(
                "INSERT OR IGNORE INTO merchants (key, updated_at) VALUES (?,?)",
                (t['merchant_key'], datetime.now().isoformat())
            )
            cur = conn.execute(
                """INSERT OR IGNORE INTO transactions
                       (date, raw_description, merchant_key, amount, is_debit,
                        source_file, imported_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (t['date'], t['raw_description'], t['merchant_key'],
                 t['amount'], t['is_debit'], t.get('source_file'),
                 datetime.now().isoformat())
            )
            inserted += cur.rowcount
    return inserted


def get_transactions(filters=None):
    filters = filters or {}
    conditions = []
    params = []

    if filters.get('debit_only', True):
        conditions.append("t.is_debit=1")
    if filters.get('category'):
        conditions.append("COALESCE(m.category, 'Uncategorized')=?")
        params.append(filters['category'])
    if filters.get('tax_status') == 'yes':
        conditions.append("t.tax_deductible=1")
    elif filters.get('tax_status') == 'no':
        conditions.append("t.tax_deductible=0")
    elif filters.get('tax_status') == 'unset':
        conditions.append("t.tax_deductible IS NULL")
    if filters.get('date_from'):
        conditions.append("t.date>=?"); params.append(filters['date_from'])
    if filters.get('date_to'):
        conditions.append("t.date<=?"); params.append(filters['date_to'])
    if filters.get('merchant_key'):
        conditions.append("t.merchant_key=?"); params.append(filters['merchant_key'])

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    with get_db() as conn:
        rows = conn.execute(f"""
            SELECT t.id, t.date, t.raw_description, t.merchant_key,
                   t.amount, t.is_debit, t.tax_deductible, t.user_override,
                   t.notes, t.source_file,
                   COALESCE(m.clean_name, t.merchant_key) as merchant_name,
                   m.category, m.business_type,
                   m.confidence_score, m.low_confidence, m.user_confirmed
            FROM transactions t
            LEFT JOIN merchants m ON t.merchant_key = m.key
            {where}
            ORDER BY t.date DESC, t.id DESC
        """, params).fetchall()
        return [dict(r) for r in rows]


def set_transaction_tax_status(transaction_id, tax_deductible):
    """Override tax status for a single transaction (sets user_override flag)."""
    with get_db() as conn:
        conn.execute(
            "UPDATE transactions SET tax_deductible=?, user_override=1 WHERE id=?",
            (tax_deductible, transaction_id)
        )


def get_summary_stats():
    with get_db() as conn:
        stats = {}

        stats['total_transactions'] = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE is_debit=1"
        ).fetchone()[0]

        stats['total_spend'] = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE is_debit=1"
        ).fetchone()[0]

        stats['tax_deductible_total'] = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE is_debit=1 AND tax_deductible=1"
        ).fetchone()[0]

        stats['unreviewed_merchants'] = conn.execute(
            "SELECT COUNT(*) FROM merchants WHERE user_confirmed=0 AND category IS NOT NULL"
        ).fetchone()[0]

        stats['low_confidence_count'] = conn.execute(
            "SELECT COUNT(*) FROM merchants WHERE low_confidence=1 AND user_confirmed=0"
        ).fetchone()[0]

        stats['unset_tax_transactions'] = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE is_debit=1 AND tax_deductible IS NULL"
        ).fetchone()[0]

        stats['by_category'] = [dict(r) for r in conn.execute("""
            SELECT COALESCE(m.category, 'Uncategorized') as category,
                   COUNT(t.id) as count,
                   COALESCE(SUM(t.amount), 0) as total,
                   COALESCE(SUM(CASE WHEN t.tax_deductible=1 THEN t.amount ELSE 0 END), 0) as tax_total
            FROM transactions t
            LEFT JOIN merchants m ON t.merchant_key = m.key
            WHERE t.is_debit=1
            GROUP BY category
            ORDER BY total DESC
        """).fetchall()]

        return stats


def get_export_data():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT
                t.date as "Date",
                COALESCE(m.clean_name, t.merchant_key) as "Merchant",
                t.raw_description as "Bank Description",
                COALESCE(m.category, 'Uncategorized') as "Category",
                m.business_type as "Business Type",
                t.amount as "Amount",
                CASE t.is_debit WHEN 1 THEN 'Debit' ELSE 'Credit' END as "Type",
                CASE t.tax_deductible
                    WHEN 1 THEN 'Yes'
                    WHEN 0 THEN 'No'
                    ELSE 'Unreviewed'
                END as "Tax Deductible",
                t.notes as "Notes",
                t.source_file as "Source File"
            FROM transactions t
            LEFT JOIN merchants m ON t.merchant_key = m.key
            ORDER BY t.date DESC
        """).fetchall()
        return [dict(r) for r in rows]
