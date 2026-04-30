# SQLAlchemy Schema Drift: Modelleriniz ile Veritabanınız Arasındaki Fark

Bir noktada herkesin başına gelir. `alembic revision --autogenerate` çalıştırırsınız, çıktıya bakarsınız ve orada, production'da hiç olmayan bir `DROP TABLE` görürsünüz. Ya da tam tersi: migration geçmişi temiz görünür ama production'daki tabloda sizi karşılayan üç ekstra sütun vardır, nereden geldiğini kimse bilmez.

Uygulama çalışıyor olduğu için bu fark haftalar boyunca fark edilmez. Sonra bir gün biri sorar: "Modellerimiz ile veritabanı arasında ne fark var, tam olarak?" O an herkes birbirine bakar.

Bu soruyu yanıtlamak için yazdığım araç: **SmartMigrate**. Geliştirici veritabanı ile SQLAlchemy modellerini karşılaştırıp eksik ya da fazla olan her şeyi tespit eden, her farkı risk sınıfına göre işaretleyen ve sonunda çalıştırılabilir SQL üreten bir kütüphane.

---

## Temel Fikir: İki Anlık Görüntü, Bir Diff

Kütüphanenin merkezinde `SchemaSnapshot` kavramı var. Bir veritabanı şemasının belirli bir andaki tam fotoğrafı: tablolar, sütunlar, tipler, index'ler, foreign key'ler, nullable/unique/default bilgileri. Bu Pydantic modeli JSON'a serileştirilebilir ve CI/CD pipeline'ında sürüm kontrolüne alınabilir.

Bu anlık görüntüler iki farklı kaynaktan çekilebiliyor:

**Modelden (çevrimdışı):** SQLAlchemy declarative model sınıfları import edilir, `Model.__table__` introspect edilir. Canlı veritabanı bağlantısı gerekmez.

**Canlı veritabanından:** `sqlalchemy.inspect(engine)` ile mevcut şema yansıtılır.

```python
from smartmigrate.snapshot import snapshot_from_models, snapshot_from_url

snap_model = snapshot_from_models("app.models", version="model")
snap_db = snapshot_from_url("mysql://root:pass@localhost:3306/mydb", version="db")
```

Her iki snapshot JSON'a serileştirilebilir. Veritabanına erişilemeyen bir ortamda önceden kaydedilmiş bir dosya kullanılabilir — bunu birazdan açıklayacağım.

---

## Differ: Ne Değişti?

İki snapshot elimizde olduğunda `diff_snapshots` fonksiyonu devreye girer. Pipeline düz bir mantıkla işler:

1. Eski snapshot'ta olup yenide olmayan tablolar → DROP
2. Yeni snapshot'ta olup eskide olmayan tablolar → ADD
3. Her iki snapshot'ta da olan tablolar için sütun ve index farklarına bakılır

Ham çıktı `DiffOp` nesnelerinin bir listesidir. Desteklenen işlem tipleri:

```
ADD_TABLE, DROP_TABLE, RENAME_TABLE
ADD_COLUMN, DROP_COLUMN, RENAME_COLUMN, MODIFY_COLUMN
ADD_INDEX, DROP_INDEX
ADD_FK, DROP_FK
```

```python
from smartmigrate import differ
from smartmigrate.safety import annotate

raw = differ.diff_snapshots(snap_db, snap_model)
annotated = annotate(raw)

for op in annotated.ops:
    print(f"[{op.risk.value:7}] {op.kind.value:20} {op.table}.{op.column or ''}")
    print(f"         Why: {op.reason}")
```

Ham diff bir liste; ama liste tek başına yeterli değil. Asıl soru her farkın ne anlama geldiği.

---

## Rename Intelligence: DROP+CREATE Değil, RENAME

Şimdi ilginç bir probleme geliyoruz.

Alembic'in autogenerate sisteminin bilinen bir kısıtlaması var: bir sütun ya da tablo yeniden adlandırıldığında sistem bunu tespit edemez. Eski isimli nesneyi DROP, yeni isimliyi CREATE olarak raporlar. Büyük tablolarda bu, gereksiz veri kaybı riski ve hatalı uyarı üretmek demektir.

"Bunu daha iyi yapabilir miyiz?" sorusu başlangıç noktası oldu. SmartMigrate'in rename detection modülü bu sorunu yapısal benzerlik ölçümü ile çözüyor.

### Sütun Yeniden Adlandırma

Bir sütun "kaybolup" başka bir sütun "belirdiğinde", iki sütun arasında bileşik bir skor hesaplanır:

```
score = 0.55 × name_sim + 0.30 × type_sim + 0.15 × pos_sim
```

- `name_sim`: `SequenceMatcher` ile iki isim arasındaki karakter benzerliği (0–1)
- `type_sim`: Tip uyumluluğu — aynı tipte 1.0, uyumlu tipte (INT ve BIGINT) 0.5, uyumsuzda 0.0
- `pos_sim`: Sütunun tablodaki sıra konumu benzerliği

Neden sadece isim benzerliğine bakmak yetmez? Çünkü `price` → `cost` gibi anlamsal farklılıklar var. Tip ve pozisyon ağırlıkları olmadan bunu yakalamak mümkün değil. Greedy best-first assignment ile her sütun en fazla bir eşleşmede kullanılır.

Varsayılan eşik `0.72`. Ortam değişkeni ile ayarlanabilir:

```bash
export SMARTMIG_COL_RENAME_THRESHOLD=0.80
```

### Tablo Yeniden Adlandırma

Tablolar için sütun kümesi üzerinden Jaccard benzerliği, isim benzerliği ile ağırlıklı olarak birleştirilir:

```python
score = 0.4 × name_similarity + 0.6 × column_jaccard
```

Eşik geçildiyse sistem `RENAME_TABLE` ya da `RENAME_COLUMN` üretir; DROP+CREATE çifti üretmez.

---

## Safety Engine: Her Değişikliğin Bir Bedeli Var

Bir diff listesine bakarken aklınızdaki gerçek soru bu değil mi: "Bu adımı çalıştırırsam ne olur?"

Bir sütun eklemek ile bir sütun silmek aynı ağırlığı taşımaz. SmartMigrate, her `DiffOp`'u üç risk seviyesinden birine atar:

| İşlem | Risk | Neden |
|-------|------|-------|
| Nullable sütun ekleme | SAFE | Mevcut satırlar NULL alır |
| Non-unique index ekleme | SAFE | Sadece performans etkilenir |
| NOT NULL sütun ekleme (default ile) | SAFE | Mevcut satırlar geçerli değer alır |
| Tablo/sütun yeniden adlandırma | CAUTION | Uygulama kodu etkilenebilir |
| Unique index ekleme | CAUTION | Duplicate varsa başarısız olur |
| Foreign key kısıtı ekleme | CAUTION | Orphan satırlar varsa başarısız olur |
| Tablo/sütun silme | DANGER | Kalıcı veri kaybı |
| NOT NULL sütun ekleme (default yok) | DANGER | Mevcut satırlar kısıtı ihlal eder |
| Farklı tip ailesine tip değişikliği | DANGER | Veri bozulması riski |
| nullable → NOT NULL geçişi | DANGER | Mevcut NULL satırlar kısıtı ihlal eder |

Her `DiffOp`'a yalnızca risk seviyesi değil; "neden bu risk?" sorusunu açıklayan bir `reason` ve nasıl azaltılacağını öneren bir `suggestion` da ekleniyor:

```
DANGER: Adding NOT NULL column 'fee' without a default to 'transaction'.
        Existing rows cannot satisfy the constraint.
Suggestion: Add a server_default so existing rows get a valid value.
            Alternatively, add as nullable first, backfill, then add NOT NULL.
```

`safety.py` dosyasındaki risk matrisi, mekanik bir diff'in ötesinde bağlamsal bir muhakeme içeriyor. `ADD_COLUMN NOT NULL` işleminin `server_default` içerip içermemesine göre SAFE ya da DANGER olarak ayrılması buna iyi bir örnek. İki satır kod, tamamen farklı riskler.

---

## Migration Graph: Doğrusal Değil, DAG

Çoğu migration sistemi değişiklikleri sıralı bir liste olarak ele alır. Bu yeterli midir? Genellikle evet ama bazen değil.

SmartMigrate farklı düşünüyor: her `DiffOp` bir düğüm, bağımlılıklar ise kenar olan bir Directed Acyclic Graph (DAG) kuruyor. Bu grafte kenarlar üç kuraldan çıkıyor:

1. **Aynı tablo içinde sıralama**: `RENAME_TABLE → ADD_COLUMN → MODIFY_COLUMN → ADD_INDEX → DROP_INDEX → DROP_COLUMN → DROP_TABLE`

2. **Foreign key bağımlılıkları**: Başka bir tabloya referans veren `ADD_COLUMN` adımı, o tablonun `ADD_TABLE` adımından sonra çalışmalıdır.

3. **Bağımsız tablolar**: Farklı tablolara ait bağımsız adımlar herhangi bir sırada çalışabilir.

DAG, `networkx` ile döngü tespitine tabi tutulur. Topological sort ile garanti altına alınmış bir çalışma sırası üretilir. Ve bu grafiği görselleştirmek de mümkün:

```bash
# Migration DAG'ını ASCII olarak görüntüle
smartmigrate graph snapshots/prod.json snapshots/dev.json

# Graphviz DOT formatında kaydet
smartmigrate graph snapshots/prod.json snapshots/dev.json --format dot --out migration.dot
dot -Tpng migration.dot -o migration.png
```

---

## Pratik Kullanım: Tek Komutla Autogenerate

Günlük kullanımda çoğu zaman tek bir soruya cevap arıyoruz: "Modellerimle veritabanım arasında ne fark var, ve bu farkı kapatacak SQL nedir?"

```bash
smartmigrate autogenerate \
  --package app.models \
  --db-url "mysql://root:pass@localhost:3306/mydb" \
  --message "add_fee_columns" \
  --out migrations/smartmigrate
```

Komut dört adımda çalışıyor:

1. Veritabanından snapshot alınır (`sqlalchemy.inspect` ile)
2. Model paketinden snapshot alınır (çevrimdışı, stub'lar ile)
3. DB → Model diff'i hesaplanır ve risk analizi yapılır
4. MigrationPlan oluşturulur, dört dosya yazılır

```
migrations/smartmigrate/
  20260429_130500_add_fee_columns.up.sql
  20260429_130500_add_fee_columns.down.sql
  20260429_130500_add_fee_columns.changelog.md
  20260429_130500_add_fee_columns.plan.json
```

`.up.sql` içinde her adım, risk seviyesi ve açıklaması ile birlikte yorumlanmış halde bulunuyor:

```sql
-- Step: 3a7f9c12ab4e
--   Adding nullable column 'fee' (DECIMAL(18,2)) to 'transaction'.
--   Risk: SAFE
-- --------------------------------------------------

ALTER TABLE `transaction` ADD COLUMN `fee` DECIMAL(18, 2) NULL;
```

DANGER içeren bir plan varsayılan olarak durdurulur. Dry-run ile önce planı görüp sonra karar verebilirsiniz:

```bash
# Dosya yazmadan planı gör
smartmigrate autogenerate --package app.models --db-url "..." --dry-run

# DANGER operasyonlarını onaylayarak geç
smartmigrate autogenerate --package app.models --db-url "..." --allow-danger
```

---

## Çevrimdışı Mod ve CI/CD

Production veritabanına CI/CD'den doğrudan bağlantı kurmak çoğunlukla mümkün değildir. Ya da mümkün olsa bile istemezsiniz.

SmartMigrate bunun için iki yol sunuyor.

**Snapshot dosyası:** Bağlantı açıkken bir kez alınır, CI'da tekrar tekrar kullanılır:

```bash
# Canlı DB'den snapshot al
smartmigrate snapshot \
  --db-url "mysql://..." --version prod-2026-04-29 --out snapshots/prod.json

# CI'da: kayıtlı snapshot ile autogenerate
smartmigrate autogenerate \
  --package app.models \
  --from-db-snapshot snapshots/prod.json \
  --message "add_fee_columns"
```

**Model snapshot'u tamamen çevrimdışı çalışır:** `snapshot_from_models` çalışırken uygulama başlatma kodu tetiklenmez. `MySQLdb`, `psycopg2` gibi native driver'lar `MagicMock` ile stub'lanır; `app.db.database.Base` gerçek bir `declarative_base()` ile değiştirilir. Redis, Celery, OpenTelemetry gibi servislerle ayağa kalkan büyük uygulamalarda bu kritik bir özellik uygulamayı başlatmadan modeli analiz edebilmek.

---

## Python API

CLI'ın arkasındaki API doğrudan kullanılabilir. Yukarıdaki her adım ayrı ayrı çağrılabilir:

```python
from smartmigrate.snapshot import snapshot_from_models, snapshot_from_url
from smartmigrate.planner import plan_from_snapshots, render_sql_file
from smartmigrate.explainer import explain_plan, generate_changelog
from smartmigrate.safety import safety_report

snap_db    = snapshot_from_url("mysql://root:pass@localhost/mydb", version="db")
snap_model = snapshot_from_models("app.models", version="model")

plan = plan_from_snapshots(snap_db, snap_model, dialect="mysql")

report = safety_report(plan)
print(f"Danger ops: {report['risk_counts']['danger']}")

up_sql = render_sql_file(plan, direction="up")
changelog = generate_changelog(plan)
print(explain_plan(plan))
```

---

## Revizyon Geçmişi

`autogenerate` her çalıştığında `smartmigrate_versions.json` dosyasına yeni bir satır ekleniyor. Bu dosya üretilen her revision'ın ID'sini, mesajını, risk özetini ve uygulanıp uygulanmadığını tutuyor.

```bash
smartmigrate history --out migrations/smartmigrate
```

```
┌─────────────────────────────────────┬──────────────────────┬───────────┬──────────┐
│ Revision ID                         │ Message              │ DB→Model  │ Status   │
├─────────────────────────────────────┼──────────────────────┼───────────┼──────────┤
│ 20260429_130500_add_fee_columns      │ add_fee_columns      │ db→model  │ pending  │
│ 20260402_091200_rename_user_id       │ rename_user_id       │ db→model  │ applied  │
└─────────────────────────────────────┴──────────────────────┴───────────┴──────────┘
```

---

## Mimari Notlar

Kütüphane on modülden oluşuyor, her birinin tek bir sorumluluğu var:

```
snapshot.py        — SchemaSnapshot üretimi (model veya canlı DB)
differ.py          — İki snapshot karşılaştırması: ham DiffOp listesi
rename_detector.py — Yapısal benzerlik ile rename tespiti
safety.py          — Her DiffOp için risk sınıflandırması
graph.py           — DiffOp'lardan DAG oluşturma ve topological sort
sql_generator.py   — DiffOp'lardan SQL DDL üretimi
planner.py         — Pipeline orkestratörü
explainer.py       — İnsan okunabilir açıklama ve changelog
versioning.py      — Revision ID ve dosya yönetimi
cli.py             — Typer tabanlı komut satırı arayüzü
```

`differ.py` risk bilmiyor; sadece farkları tespit ediyor. `safety.py` SQL bilmiyor; sadece risk atıyor. `sql_generator.py` bağımlılık bilmiyor; sadece SQL üretiyor. Bu ayrım test edilebilirliği ciddi ölçüde artırıyor. Her katman izole biçimde test edilebilir:

```python
def test_not_null_no_default_is_danger():
    old = snap("a", {"t": table("t", [col("id")])})
    new = snap("b", {"t": table("t", [col("id"), col("required", nullable=False)])})
    diff = quick_diff(old, new)
    add_ops = [op for op in diff.ops if op.kind == DiffKind.ADD_COLUMN]
    assert add_ops[0].risk == RiskLevel.DANGER
```

---

## Neden Alembic'in Yanında?

SmartMigrate, Alembic’in yerine geçmek için değil; onun görmediği yerleri yakalamak için aslında.

Rename işlemlerini DROP+CREATE diye yanlış yorumlamak yerine gerçekten “rename” olduğunu anlamak
Yapılan değişikliklerin neden riskli olabileceğini bulmak
Migration adımları arasındaki ilişkileri takip etmek
Model snapshot’larını CI/CD sürecinde kayıt altında tutar

Beraber kullanıldığında güzel çalışırlar:
SmartMigrate neyin değiştiğini anlamanıza yardım eder, Alembic o değişikliği uygular.
---

## Kurulum

```bash
pip install smartmigrate
```

Kaynaktan kurmak ve demo çalıştırmak için — veritabanı bağlantısı gerekmez:

```bash
git clone https://github.com/bayraktarulku/smartmigrate
cd smartmigrate
pip install -e .
python demo.py
```

Demo iki snapshot karşılaştırıyor: v1.5.0 → v1.6.0. Sütun yeniden adlandırma tespiti, NOT NULL sütun riski, yeni tablo ve düşürülen tablo — hepsini terminalde görebilirsiniz.

---

## Sonuç

Modeller ile veritabanı arasındaki fark bir bug değil. Bir kaçınılmazlık. Soru, bu farkı nasıl ve ne sıklıkla bulduğumuz.

SmartMigrate her değişiklik için "bu neden risk taşıyor?" sorusunu yanıtlayan, rename'leri veri kaybı olarak yanlış yorumlamayan ve migration'ları bağımsız adımlar değil birbirine bağlı bir graf olarak modelleyen bir yaklaşım sunuyor. Eksik ya da hatalı gördüğünüz bir şey varsa issue açabilirsiniz.

Kaynak kodu: **github.com/bayraktarulku/smartmigrate**

---

## Kaynaklar

- [Alembic — SQLAlchemy Database Migrations](https://alembic.sqlalchemy.org/en/latest/)
- [Directed Acyclic Graph (DAG) — Wikipedia](https://en.wikipedia.org/wiki/Directed_acyclic_graph)
- [Airflow DAGs: Automate Your ETL Process with SQL, Python and SQLAlchemy](https://medium.com/@n_sabab/airflow-dags-automate-your-etl-process-with-sql-python-and-sqlalchemy-96435ade16c5)
- [SQLAlchemy — The Python SQL Toolkit and Object Relational Mapper](https://www.sqlalchemy.org/)
- [Pydantic — Data Validation using Python Type Hints](https://docs.pydantic.dev/)
- [NetworkX — Network Analysis in Python](https://networkx.org/)
