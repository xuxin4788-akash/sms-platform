"""Existing pricing settings shared by the SMS and reporting services."""
from types import SimpleNamespace


def install(app, deps):
    get_db = deps.get_db
    invalidate_stats_cache = deps.invalidate_stats_cache

    # ---------- Configuracion de facturacion ----------
    # Coste por SMS enviado (se cobra por intento/envio, exitoso o fallido).
    BILLING_PRICE_KEY = 'sms_unit_price'
    # Precio por defecto si el administrador aun no lo configura.
    DEFAULT_SMS_UNIT_PRICE = 0.0

    def get_sms_unit_price(db=None):
        """Devuelve el precio por SMS configurado por el administrador (float)."""
        own = db is None
        if own:
            db = get_db()
        try:
            row = db.execute(
                "SELECT value FROM system_settings WHERE key=?", (BILLING_PRICE_KEY,)
            ).fetchone()
            if row and row['value'] not in (None, ''):
                return round(float(row['value']), 6)
        except (ValueError, TypeError):
            pass
        return DEFAULT_SMS_UNIT_PRICE

    def get_country_sms_unit_price(country, db=None):
        """Precio por SMS del pais. Prioridad: sms_billing_prices (pestaña Facturacion)
    > sms_api_configs.unit_price (config de API por pais). 0 si no esta configurado."""
        if not country:
            return 0.0
        own = db is None
        if own:
            db = get_db()
        row = db.execute(
            "SELECT unit_price FROM sms_billing_prices WHERE UPPER(country) = UPPER(?) "
            "AND is_active = 1 ORDER BY id LIMIT 1", (str(country),)
        ).fetchone()
        if row and row['unit_price'] is not None:
            try:
                return round(float(row['unit_price']), 6)
            except (ValueError, TypeError):
                pass
        row = db.execute(
            "SELECT unit_price FROM sms_api_configs WHERE UPPER(country) = UPPER(?) "
            "ORDER BY id LIMIT 1", (str(country),)
        ).fetchone()
        if row and row['unit_price'] is not None:
            try:
                return round(float(row['unit_price']), 6)
            except (ValueError, TypeError):
                return 0.0
        return 0.0

    def set_sms_unit_price(price, db=None):
        own = db is None
        if own:
            db = get_db()
        is_pg = getattr(db, 'db_type', 'sqlite') == 'postgres'
        ts = "CURRENT_TIMESTAMP" if is_pg else "datetime('now')"
        if is_pg:
            db.execute(
                "INSERT INTO system_settings(key, value, updated_at) VALUES(?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP",
                (BILLING_PRICE_KEY, str(price))
            )
        else:
            db.execute(
                "INSERT INTO system_settings(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (BILLING_PRICE_KEY, str(price))
            )
        if own:
            db.commit()
            invalidate_stats_cache()

    return SimpleNamespace(
        BILLING_PRICE_KEY=BILLING_PRICE_KEY, DEFAULT_SMS_UNIT_PRICE=DEFAULT_SMS_UNIT_PRICE,
        get_sms_unit_price=get_sms_unit_price,
        get_country_sms_unit_price=get_country_sms_unit_price,
        set_sms_unit_price=set_sms_unit_price,
    )
