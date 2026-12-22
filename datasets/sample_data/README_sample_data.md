# Bundled sample dataset

`synthetic_food_spoilage_sample.csv` is **SYNTHETIC**. It is produced by `ml_models/sample_data.py` from a documented
rule (see that file's docstring) plus 6% label noise. A model trained on it learns that rule; its metrics say
nothing about real food spoilage. It has no `remaining_shelf_life_days` column, so shelf-life estimation stays disabled.
Regenerate: `python ml_models/sample_data.py datasets/sample_data/synthetic_food_spoilage_sample.csv`
Use a real, labelled dataset for any real decision.
