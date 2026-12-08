# ML models: segmentation and demand forecasting

Two notebooks run as tasks of the daily job on serverless compute, read the gold tables, log every run to MLflow and register the models in Unity Catalog. The forecasting logic lives in a plain Python package, [`src/forecasting/`](../src/forecasting), which the notebook imports and CI unit-tests:

| Notebook | Schedule | Models (Unity Catalog) | Output tables |
|---|---|---|---|
| [`src/ml/01_store_segmentation.py`](../src/ml/01_store_segmentation.py) | Mondays or `force_retrain_segments=true` | `store_segmentation`, `product_segmentation` | `ml_store_segments`, `ml_store_segment_profiles`, `ml_product_segments` |
| [`src/ml/02_demand_forecast.py`](../src/ml/02_demand_forecast.py) | daily | `product_demand_forecaster`, `market_traffic_forecaster` | `ml_demand_forecast`, `ml_market_forecast`, `ml_strong_dates`, `ml_price_sensitivity`, `ml_forecast_backtest`, `ml_forecast_metrics`, `ml_model_leaderboard`, `ml_model_selection_strategies`, `ml_feature_importance` |

The product clusters from the first notebook choose the forecasting model in the second one: **cluster-based demand forecasting with model selection** (section 2).

## 1. Store segmentation (k-means)

**Question:** which stores sell the same way, beyond how much they sell?

**Features per store** (113 stores with 60+ days of sales, standardized): average daily net sales, average ticket, units per ticket, discount rate, drive-thru and delivery share (new-POS days only, because the legacy POS did not record delivery), lunch, dinner and late-night shares, weekend index, game-day sensitivity (lift on regional game days minus lift on no-game days), year-over-year growth, combo share and value-menu share.

**Method:** `StandardScaler` + `KMeans`. k is chosen by silhouette among 3..7, taking the smallest k within 0.02 of the best score: k = 4 (silhouette 0.136; k=3: 0.103, k=5: 0.125, k=6: 0.090). Segment names come from each centroid's most distinctive standardized features.

| Segment | Stores | Avg daily net sales | Avg ticket | Delivery share | Where |
|---|---:|---:|---:|---:|---|
| High-volume · more items per order, bigger baskets | 32 | $3,653 | $13.94 | 10% | 12 in Tulsa, 7 in DFW, 6 among the new stores without city |
| Mid-volume · fewer items per order, lunch-driven | 52 | $2,643 | $12.84 | 12% | 33 in DFW |
| Mid-volume · delivery-heavy, low drive-thru | 17 | $2,643 | $13.57 | 18% | 10 in DFW |
| Low-volume · light dinner, lunch-driven | 12 | $1,939 | $11.72 | 10% | 8 in DFW |

The silhouette is modest: stores form a continuum rather than separate islands. The segments are a practical grouping for targeting and for comparing like with like, not a claim of natural clusters.

**Product demand-pattern clusters** (143 menu items and bundles with 5,000+ units): weekday profile, weekend lift, daily and monthly variability, 90-day trend, share sold inside combos and volume. k = 3 (silhouette 0.23): a high-volume steady core (95 products), a Friday-peaking group (37) and a small volatile group (11, mostly limited-time items).

## 2. Demand forecasting

### Targets and features

* **Product & combo model:** daily units sold at menu price, chain level, for the top 25 menu items and 18 bundles (combos, platters, boxes): 43 series. Priced units are the target because combo components are recorded differently by the legacy and the new POS, so total units have a structural break at the migration. Kitchen demand for components follows from the bundle forecasts.
* **Market traffic model:** tickets per store and net sales per store, per market and day.
* **Features known in advance for every future day:**
  * calendar: weekday, month, week, day of month, holiday, school period, pay-day window, Taco Tuesday
  * sports exposure: share of the market's stores with a regional NFL, college football, NBA, MLB/MiLB, NHL or MLS game, games at local venues, postseason, national marquee
  * commercial plan: menu price and price index vs the product's median price, stores selling the product
  * context: active stores, POS migration share
  * level: product level lagged 98 days (both the 28-day level and the same-weekday level), longer than the forecast horizon so it is available identically in training, backtest and future
* **Models:**
  * Market traffic: scikit-learn `HistGradientBoostingRegressor` on log1p(target), one global model per target, with categorical features (market, holiday) converted inside the pipeline. This lets the registered model take plain strings and carry an MLflow signature.
  * Products and combos: the model is **chosen per product cluster** from eight candidates, the same gradient-boosting model among them (next section).

### Evaluation (backtest)

The backtest window is 2026-07-01 to 2026-09-27: the last 89 days with data (`backtest_start = auto`). Every model is trained on data up to 2026-06-30 and compared with a **seasonal-naive baseline**, the same-weekday average of the 8 weeks before the cutoff. Accuracy is **WMAPE** = sum(|actual - forecast|) / sum(|actual|): the MAPE weighted by volume, so big sellers count more. It is the same formula earlier versions of these docs called WAPE.

| Series | Forecast WMAPE | Seasonal naive | Notes |
|---|---:|---:|---|
| Chain daily tickets (sum of markets) | **3.3%** | 3.9% | |
| Tickets per store, by market (6 markets) | **4.3%** | 5.1% | beats the baseline in 5 of 6 markets, ties in 1 |
| Net sales per store, by market | **4.3%** | 4.5% | |
| All 43 product series | **7.5%** | 8.1% | cluster-based model selection; the previous method scored 9.4% |
| Single menu items, 25 series | **7.2%** | 7.9% | previous method 9.6% |
| Bundles (combos, platters, boxes), 18 series | **9.7%** | 10.4% | previous method 7.6%: see the trade-off below |

### Cluster-based model selection (products and combos)

**The idea:** products that share a demand pattern should share the forecasting method that works best for that pattern. The k-means demand-pattern clusters from section 1 (`ml_product_segments`) define the groups. Each group's model is chosen by its out-of-sample error, not decided up front. The code is in [`src/forecasting/model_selection.py`](../src/forecasting/model_selection.py).

1. **Candidate library.** Eight models, from the simplest to the one used before:

   | Candidate | What it is |
   |---|---|
   | `seasonal_naive_8w` | same-weekday average of the 8 weeks before the forecast origin (the baseline) |
   | `seasonal_naive_4w` | the same with 4 weeks, so it reacts faster to level shifts such as a price change |
   | `holt_winters` | exponential smoothing per series: damped additive trend, weekly seasonality, log units (statsmodels) |
   | `global_gbm` | the previous model: one gradient-boosting model for all series with calendar, sports, price, assortment and lagged-level features |
   | `cluster_gbm` | the same features, one model per demand-pattern cluster |
   | `blend_gbm_naive`, `blend_gbm_hw`, `blend_cluster_gbm_naive` | 50/50 averages of two of the above |

2. **Rolling-origin backtest.** Every candidate is refit at four forecast origins, 30 days apart, using only the data before each origin. It is scored on the following 91 days, the length of the production horizon. All four selection windows end before the test window:

   | Window | Forecast origin | Last day scored | Trained on data up to |
   |---|---|---|---|
   | selection 1 | 2026-01-01 | 2026-04-01 | 2025-12-31 |
   | selection 2 | 2026-01-31 | 2026-05-01 | 2026-01-30 |
   | selection 3 | 2026-03-02 | 2026-05-31 | 2026-03-01 |
   | selection 4 | 2026-04-01 | 2026-06-30 | 2026-03-31 |
   | test | 2026-07-01 | 2026-09-27 | 2026-06-30 |

3. **Selection group and rule.** A group is the product's demand-pattern cluster, split into menu items and bundles (`selection_level = cluster_role`). Within a group, errors are pooled over all its series, days and selection windows, and the candidate with the lowest pooled WMAPE is the group's champion.
4. **Out-of-sample test.** The champions chosen on the selection windows are scored on the test window, together with other ways of choosing: per cluster only, one model for everything, per series, the naive baseline, and the previous method.
5. **Production.** The same procedure moves forward to the latest four windows, which end on the last day with data. The champions are refit on all history and forecast the next 95 days. `ml_demand_forecast.method` records the model behind every row.

**Results.** WMAPE on the 43 product series, each choice made only with data before the window it is scored on. Jul-Sep is the production backtest (`ml_model_selection_strategies`). Apr-Jun is an independent earlier quarter, run with [`tools/ml/evaluate_model_selection.py`](../tools/ml/evaluate_model_selection.py) (selection windows before April):

| Way of choosing the model | Jul-Sep 2026 | Apr-Jun 2026 | Jul-Sep menu items | Jul-Sep bundles |
|---|---:|---:|---:|---:|
| **Per cluster and product role (in production)** | **7.49%** | 6.39% | 7.23% | 9.73% |
| Per demand-pattern cluster | 7.61% | **6.36%** | 7.23% | 10.91% |
| One model for all series | 8.44% | **6.36%** | 8.36% | 9.14% |
| Per series, best of all candidates | 8.44% | 6.59% | 8.50% | 7.98% |
| Seasonal naive for every series | 8.12% | 7.53% | 7.85% | 10.39% |
| Previous method: per series, best of GBM / naive / blend on one validation window | 9.39% | 7.05% | 9.61% | 7.59% |

![Model selection strategies](images/model_selection.png)

**Robustness: the result does not hinge on one lucky model fit.** While validating this work, two runs on identical data gave different results for the previous method (9.8% and 7.7% in Jul-Sep). The cause was scikit-learn's default early stopping. Above 10,000 rows it holds out a random 10% of the rows, chosen by position, and Spark returns query results in no fixed order, so each run trained a slightly different gradient-boosting model. Choices made from that model's backtest error then flipped. The model now trains with a fixed budget of 600 iterations and no random holdout, so every run is reproducible; a unit test feeds it shuffled rows. To check that the conclusion does not depend on that choice, the comparison was repeated with early stopping on, under four different random seeds:

| WMAPE over 5 model configurations | Jul-Sep 2026 | Apr-Jun 2026 |
|---|---:|---:|
| Per cluster and product role | 7.49% - 8.82% (4 of 5 runs at 7.5-7.6%) | 6.28% - 6.81% |
| Previous method | 8.22% - 9.59% | 6.79% - 7.54% |
| Seasonal naive (no model) | 8.12% | 7.53% |

Cluster-based selection beats the previous method in all 10 window-configuration pairs, and the seasonal-naive baseline in 9 of 10. It is also the most stable choice. The previous per-series choice moves by up to 1.4 points with the random holdout; the cluster-based choice stays within 0.1 points in 4 of 5 runs.

Champions chosen for the forecast now in production (latest four windows):

| Selection group (cluster · role) | Series | Champion | WMAPE |
|---|---:|---|---:|
| High volume, soft fri · Menu item | 23 | `seasonal_naive_4w` | 9.2% |
| High volume, soft fri · Bundle | 12 | `global_gbm` | 8.3% |
| Fri peak, soft wed · Bundle | 6 | `blend_cluster_gbm_naive` | 7.2% |
| Fri peak, soft wed · Menu item | 2 | `cluster_gbm` | 5.4% |

**Reading.**

* **It is feasible, and it beats what we had.** Total error falls from 9.4% to 7.5% (-20%) in Jul-Sep and from 7.1% to 6.4% in Apr-Jun, and the product forecast now beats the seasonal-naive baseline in both quarters. The clusters, backtest and metrics already existed; the new parts are the candidate library and the selection rule. The notebook runs about one minute longer (8 candidates x 5 windows), 5 minutes in total on serverless.
* **Why it wins.** A group's choice rests on thousands of product-days over four windows instead of one series over one window, so it holds out of sample. Choosing per series, even among all candidates, overfits (8.4%). The previous per-series choice on a single window did not survive the July 2026 price increase (9.4%). The richer library helps too: the 4-week naive adapts faster to the new price level, and the per-cluster models fit each pattern.
* **What the clusters add.** In Jul-Sep, one choice for all series picked a gradient-boosting blend and scored 8.4%. Choosing per cluster kept the 4-week naive for the menu items of the large high-volume cluster and scored 7.6%. In Apr-Jun both coincide (6.4%). The demand-pattern clustering was built to describe products, not to forecast them: 35 of the 43 forecast series fall in one cluster and none in the "volatile" one. Splitting each cluster by role is what helps bundles (10.9% to 9.7%).
* **Trade-off on bundles.** The previous method still forecasts bundles better (7.6% in Jul-Sep, 6.3% in Apr-Jun). A few combos had assortment changes (e.g. the Party Combo was delisted from 114 to 97 stores), and only the gradient-boosting model sees those through the stores-selling feature; per-series selection picked it for exactly those combos. Total error, weighted by volume, is what the kitchen and the purchasing plan consume, and it drops 20%. Every run keeps measuring the trade-off.
* **Next steps:**
  * a forecasting-oriented clustering (volatility, intermittency, trend, price and assortment sensitivity) so the groups separate methods better;
  * a per-series choice for bundles only, to be validated on a third quarter so it is not tuned on the two used here;
  * the same selection for store-level traffic, with the store segments as groups, for labor scheduling per store;
  * intermittent-demand models for limited-time items;
  * re-checking the choice as post-migration history grows.

**Monitoring.** Every run writes all the strategies, the previous method included, to `ml_model_selection_strategies`, and the candidate leaderboards to `ml_model_leaderboard`. The Forecasts page of the dashboard shows both, so a drop of the cluster-based choice below the alternatives is visible the next morning. The notebook parameter `selection_level` (`cluster_role`, `cluster`, `series` or `global`) switches the rule without a code change.

**What drives the forecasts** (permutation importance on the backtest): market and weekday dominate traffic. Product identity and stores selling dominate product demand, followed by the lagged same-weekday level. Sports and holiday features carry little weight at the daily chain or market level. This is consistent with the measured event effects of a few percent (see [06](06_analysis_and_business_value.md)).

### Prediction bands

P10-P90 bands come from the log residuals of each product's champion over all five backtest windows (about 450 days per series instead of 89), and from the backtest residuals of each market for traffic, so volatile series get wider bands.

### Strong and weak dates

For every day, historical or forecast, chain and market tickets are compared with the median of the same weekday in the 3 weeks before and after (excluding holidays). A day is **strong** at +7% or more and **weak** at -10% or less. `drivers` lists what coincides with the day (holiday, regional or marquee games, Taco Tuesday, pay-day window); it is a list of co-occurring factors, not a causal attribution.

Forecast window 2026-09-28 to 2026-12-31: 2.20M tickets and $31.1M net sales (P10-P90 $30.0M-$33.3M). The sports schedules are refreshed daily, so the December dates reflect the bowl games and NFL games published by the December 7 run:

| Date | Expected vs baseline | Class | Coinciding factors |
|---|---:|---|---|
| Sun Oct 25 | -14.6% | Weak | NFL Sunday (Giants at Texans) |
| Thu Nov 26 | -14.4% | Weak | Thanksgiving Day, Eagles at Cowboys, TCU at Texas Tech |
| Fri Dec 11 | +7.5% | Strong | none of the tracked factors |
| Sun Dec 20 | +11.0% | Strong | Cowboys at Rams, Jaguars at Texans, last Sunday before Christmas |
| Sat Dec 26 | +7.1% | Strong | none of the tracked factors (day after Christmas) |
| Sun Dec 27 | +7.6% | Strong | Jaguars at Cowboys |
| Thu Dec 31 | -10.8% | Weak | New Year's Eve, Texas Bowl, Sun Bowl |

Known limitation: the Christmas-week 2025 exports are missing (Dec 22-30), so the models never saw a Christmas. Christmas Eve and Day 2026 forecasts should be overridden with the stores' operating hours.

### Price sensitivity

`ml_price_sensitivity` re-scores the forecast horizon with every menu price 5% higher, using the gradient-boosting model (the candidate that sees prices). Value items respond as expected:

| Product | Current price | Units change at +5% | Implied elasticity |
|---|---:|---:|---:|
| Party Burrito | $1.93 | -4.3% | -0.85 |
| Party Quesadilla | $1.95 | -2.3% | -0.47 |
| Cheesecake Chimi (2) | $4.13 | -2.3% | -0.46 |
| Medium Drink Paper | $3.03 | -2.0% | -0.40 |

For most core items (31 of 43) the model shows no response or a positive one, which is not plausible economically. The individual elasticities also move when the model is retrained (with the reproducible fixed-budget model, Party Burrito went from -0.54 to -0.85), another sign that the data cannot pin them down. Historical price changes came in chain-wide waves (April-May 2025, July 2026) that coincided with seasonal demand changes, so observational data cannot separate the price effect. **Recommendation:** run controlled price tests (matched store groups, using the store segments) before relying on elasticities for non-value items.

## Reproducibility

* Every run logs to MLflow:
  * parameters, including the selection windows, candidates and selection level;
  * metrics: silhouette by k, and the WMAPE of every selection strategy;
  * artifacts: segment names, `leaderboard.csv`, `selection_strategies.csv`, `champion_by_group.json`, `champion_by_series.json`;
  * the model with its signature and input example.
* Models are registered in Unity Catalog under the pipeline schema (`store_segmentation`, `product_segmentation`, `product_demand_forecaster`, `market_traffic_forecaster`). `product_demand_forecaster` is the gradient-boosting candidate: it serves the price scenario and the groups whose champion uses it. Rule-based candidates (naive, Holt-Winters) are refit inside the run and need no registry.
* Output rows carry `mlflow_run_id` and `created_at`. The notebooks are parameterized by catalog, schema, horizon, backtest start, number of selection windows and selection level.
* The forecasting library ([`src/forecasting/`](../src/forecasting)) is unit-tested in CI with synthetic series ([`tests/test_model_selection.py`](../tests/test_model_selection.py)): WMAPE, window construction without leakage, the seasonal naive, Holt-Winters, champion choice at every level, and an end-to-end backtest.
