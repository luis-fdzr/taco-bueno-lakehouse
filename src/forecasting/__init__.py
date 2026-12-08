"""Forecasting library used by the ML notebooks (src/ml) and unit-tested in CI.

* `features`: calendar, sports-exposure and lagged-level features shared by the product and market models.
* `model_selection`: candidate demand models, rolling-origin backtests, WMAPE leaderboards and the
  cluster-level choice of the model that forecasts each product.

Pure pandas / numpy / scikit-learn / statsmodels: nothing here touches Spark, so the same code runs in a
Databricks notebook and on a laptop.
"""
