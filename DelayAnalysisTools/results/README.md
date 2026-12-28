# Saved results

Outputs of the scripts in the parent folder for 21 October to 20 November 2026 (31 days), saved on 8 December 2026.

| Number | Exact value | Where |
|---|---|---|
| Bus movements between stops | 3,584,177 | `summary_metrics.json`, `network.edge_traversals` |
| Stops observed | 2,343 | `summary_metrics.json`, `network.stops_observed` |
| Route segments observed | 2,684 | `summary_metrics.json`, `network.edges_observed` |
| Share of added delay on the top 5% of segments | 47.4% | `summary_nullmodels.json`, `B_location.top5pct_edges_share.real` |
| The same share when delays are shuffled along each route | 23.6% (average of 100 shuffles) | `summary_nullmodels.json`, `B_location.top5pct_edges_share.null_mean` |
| How long a delay of 2 minutes or more lasts | 8 stops (median) | `summary_metrics.json`, `spread.median_spread_stops` |

**Added delay** counts only time lost on a segment. Time recovered isn't subtracted.

**How long a delay lasts** is the number of later stops on the same trip until less than half of the added delay is left. In 69% of cases more than half was still there when the trip ended, so the trip's end often limits this number.

| File | Contents |
|---|---|
| `summary_metrics.json`, `summary_nullmodels.json` | Headline numbers |
| `edge_delay_stats.csv` | Delay statistics for every segment |
| `edge_delay_spread.csv` | Where delays of 2 minutes or more start, and how far they last |
| `null_B_location_edges.csv` | Each segment compared with the shuffled delays |
| `network_delay_profile_15min.csv` | Average delay by time of day |

The scripts also write larger files that aren't stored here. Running them again overwrites the files above.

Based on Halifax Transit's open data, Halifax Regional Municipality.
