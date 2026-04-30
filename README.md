# SmartMigrate

DAG tabanlı, SQLAlchemy projeleri için şema migration motoru. Alembic gerektirmez.

## Özellikler

- **Rename tespiti** — yapısal benzerlik skorlamasıyla sütun/tablo yeniden adlandırmayı DROP+CREATE yerine doğru olarak tanır
- **DAG tabanlı migration grafiği** — networkx ile bağımlılık grafiği kurar, doğru topological sırada çalışır
- **Risk sınıflandırması** — her işlem `SAFE`, `CAUTION` veya `DANGER` olarak etiketlenir
- **Çevrimdışı model incelemesi** — DB bağlantısı olmadan SQLAlchemy modellerinden snapshot alır
- **Versiyonlu revizyonlar** — `.up.sql`, `.down.sql`, `.changelog.md`, `.plan.json`
- **MySQL ve PostgreSQL** desteği

## Kurulum

```bash
pip install smartmigrate
# veya kaynaktan:
git clone https://github.com/bayraktarulku/smartmigrate && cd smartmigrate
pip install -e .
```

## Hızlı Başlangıç

```bash
# 1. Model snapshot'ı al (DB bağlantısı gerekmez)
smartmigrate snapshot --package app.models --version dev --out snapshots/dev.json

# 2. Canlı DB snapshot'ı al
smartmigrate snapshot --db-url "mysql://root:pass@localhost:3306/mydb" \
  --version prod --out snapshots/prod.json

# 3. Karşılaştır
smartmigrate diff snapshots/prod.json snapshots/dev.json

# 4. Migration üret
smartmigrate autogenerate \
  --package app.models \
  --db-url "mysql://root:pass@localhost:3306/mydb" \
  --message "add_fee_columns" \
  --out migrations/
```

Üretilen dosyalar:
```
migrations/
  20260429_130500_add_fee_columns.up.sql
  20260429_130500_add_fee_columns.down.sql
  20260429_130500_add_fee_columns.changelog.md
  20260429_130500_add_fee_columns.plan.json
```

## CI / Çevrimdışı

```bash
# DB'ye erişim varken snapshot kaydet
smartmigrate snapshot --db-url "mysql://..." --version prod --out snapshots/prod.json

# CI'da kaydedilmiş snapshot'tan çalış
smartmigrate autogenerate \
  --package app.models \
  --from-db-snapshot snapshots/prod.json \
  --message "add_fee_columns"
```

## CLI Komutları

| Komut           | Açıklama                                        |
|-----------------|-------------------------------------------------|
| `snapshot`      | Model veya canlı DB'den şema snapshot'ı al      |
| `diff`          | İki snapshot dosyasını karşılaştır              |
| `plan`          | Dosya yazmadan migration planı göster           |
| `generate`      | `.up.sql` / `.down.sql` / `.changelog.md` yaz  |
| `autogenerate`  | Tam pipeline: DB vs model → versiyonlu dosyalar |
| `history`       | Revizyon geçmişini göster                       |

```bash
smartmigrate <komut> --help
```

## Python API

```python
from smartmigrate.snapshot import snapshot_from_models, snapshot_from_url
from smartmigrate.planner import plan_from_snapshots, render_sql_file
from smartmigrate.explainer import explain_plan

snap_db    = snapshot_from_url("mysql://root:pass@localhost/mydb", version="db")
snap_model = snapshot_from_models("app.models", version="model")

plan = plan_from_snapshots(snap_db, snap_model)
print(explain_plan(plan))
print(render_sql_file(plan, direction="up"))
```

## Risk Seviyeleri

| Seviye    | Örnekler                                                          |
|-----------|-------------------------------------------------------------------|
| `SAFE`    | Nullable sütun ekle, non-unique index ekle, FK kaldır             |
| `CAUTION` | Sütun/tablo yeniden adlandır, unique index ekle, FK ekle          |
| `DANGER`  | Sütun/tablo kaldır, DEFAULT'suz NOT NULL sütun ekle, tip değiştir |

`DANGER` işlemler varsayılan olarak komutu durdurur. Geçmek için `--allow-danger` ekle.

## Gereksinimler

- Python 3.9+
- SQLAlchemy 1.4+, pydantic 1.9+/2.x, networkx 2.6+, typer 0.9+, rich 13+

## Test

```bash
pip install -e ".[dev]"
pytest
```

## Lisans

MIT — [LICENSE](LICENSE)
