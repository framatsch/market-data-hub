import json, sys, urllib.parse, urllib.request, time
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:18428"
W = sys.argv[2] if len(sys.argv) > 2 else "24h"
T = int(time.time())
def q(expr):
    u = f"{BASE}/api/v1/query?" + urllib.parse.urlencode({"query": expr, "time": T})
    d = json.load(urllib.request.urlopen(u))
    return [({k: v for k, v in r["metric"].items() if k in ("source","provider","operation","status","exported_endpoint","cache_status")}, float(r["value"][1])) for r in d["data"]["result"]]
out = {"evaluated_at": T, "window": W, "results": {}}
Q = {
 "count_by_source": f'sum by (source) (increase(mdh_data_requests_total[{W}]))',
 "count_total": f'sum(increase(mdh_data_requests_total[{W}]))',
 "redis_hit_ratio": f'sum(increase(mdh_data_requests_total{{source="redis"}}[{W}])) / sum(increase(mdh_data_requests_total[{W}]))',
 "p50_by_source": f'histogram_quantile(0.5, sum by (le, source) (rate(mdh_data_request_duration_seconds_bucket[{W}])))',
 "p95_by_source": f'histogram_quantile(0.95, sum by (le, source) (rate(mdh_data_request_duration_seconds_bucket[{W}])))',
 "p99_by_source": f'histogram_quantile(0.99, sum by (le, source) (rate(mdh_data_request_duration_seconds_bucket[{W}])))',
 "mean_by_source": f'sum by (source) (increase(mdh_data_request_duration_seconds_sum[{W}])) / sum by (source) (increase(mdh_data_request_duration_seconds_count[{W}]))',
 "count_by_endpoint_source": f'sum by (exported_endpoint, source) (increase(mdh_data_request_duration_seconds_count[{W}])) > 0',
 "p95_by_endpoint_source": f'histogram_quantile(0.95, sum by (le, exported_endpoint, source) (rate(mdh_data_request_duration_seconds_bucket[{W}])))',
 "hit_ratio_by_endpoint": f'sum by (exported_endpoint) (increase(mdh_data_requests_total{{source="redis"}}[{W}])) / sum by (exported_endpoint) (increase(mdh_data_requests_total[{W}]))',
 "provider_calls": f'sum by (provider, operation, status) (increase(mdh_provider_request_duration_seconds_count[{W}])) > 0',
 "provider_p50": f'histogram_quantile(0.5, sum by (le, provider) (rate(mdh_provider_request_duration_seconds_bucket{{status="success"}}[{W}])))',
 "provider_p95": f'histogram_quantile(0.95, sum by (le, provider) (rate(mdh_provider_request_duration_seconds_bucket{{status="success"}}[{W}])))',
 "provider_p99": f'histogram_quantile(0.99, sum by (le, provider) (rate(mdh_provider_request_duration_seconds_bucket{{status="success"}}[{W}])))',
 "provider_error_ratio_total": f'(sum(increase(mdh_provider_request_duration_seconds_count{{status=~"error|timeout"}}[{W}])) or vector(0)) / sum(increase(mdh_provider_request_duration_seconds_count[{W}]))',
 "provider_error_ratio": f'sum by (provider) (increase(mdh_provider_request_duration_seconds_count{{status=~"error|timeout"}}[{W}])) / sum by (provider) (increase(mdh_provider_request_duration_seconds_count[{W}]))',
 "db_count": f'sum by (operation) (increase(mdh_db_operation_duration_seconds_count[{W}]))',
 "db_p50": f'histogram_quantile(0.5, sum by (le, operation) (rate(mdh_db_operation_duration_seconds_bucket{{status="ok"}}[{W}])))',
 "db_p95": f'histogram_quantile(0.95, sum by (le, operation) (rate(mdh_db_operation_duration_seconds_bucket{{status="ok"}}[{W}])))',
 "db_p99": f'histogram_quantile(0.99, sum by (le, operation) (rate(mdh_db_operation_duration_seconds_bucket{{status="ok"}}[{W}])))',
 "db_error_ratio": f'(sum(increase(mdh_db_operation_duration_seconds_count{{status="error"}}[{W}])) or vector(0)) / sum(increase(mdh_db_operation_duration_seconds_count[{W}]))',
 "redis_count": f'sum by (operation) (increase(mdh_cache_operation_duration_seconds_count[{W}]))',
 "redis_p95": f'histogram_quantile(0.95, sum by (le, operation) (rate(mdh_cache_operation_duration_seconds_bucket{{status="ok"}}[{W}])))',
 "redis_p99": f'histogram_quantile(0.99, sum by (le, operation) (rate(mdh_cache_operation_duration_seconds_bucket{{status="ok"}}[{W}])))',
 "redis_error_ratio": f'(sum(increase(mdh_cache_operation_duration_seconds_count{{status="error"}}[{W}])) or vector(0)) / sum(increase(mdh_cache_operation_duration_seconds_count[{W}]))',
 "history_store_reads": f'sum by (result) (increase(mdh_history_store_reads_total[{W}])) > 0',
 "upstream_attempts": f'sum by (provider) (increase(mdh_provider_upstream_requests_total[{W}]))',
 "rate_limits_series": 'count(mdh_provider_rate_limits_total)',
 "concurrent_miss_series": 'count(mdh_cache_concurrent_miss_total)',
 "burst_max_rps_1m": f'max_over_time(sum(rate(mdh_data_requests_total[1m]))[{W}:1m])',
 "avg_rps": f'sum(rate(mdh_data_requests_total[{W}]))',
 "active_minutes": f'count_over_time((sum(increase(mdh_data_requests_total[1m])) > 0)[{W}:1m])',
}
for k, e in Q.items():
    try: out["results"][k] = {"query": e, "values": q(e)}
    except Exception as ex: out["results"][k] = {"query": e, "error": str(ex)}
json.dump(out, sys.stdout, indent=1)
