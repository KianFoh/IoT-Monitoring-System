import { useEffect, useMemo, useRef, useState } from "react";
import { devicesApi } from "../../../api/devicesApi";
import type {
  ChartFilterMode,
  ChartRangePreset,
  DataFieldMetric,
  DataFieldType,
  LineGranularity,
} from "../types/deviceDataChartTypes";
import {
  getCustomRangeLimitEnd,
  parseNumericValue,
  toCustomRangeInputIso,
} from "../utils/deviceDataChartUtils";
import { getRangeGranularity } from "../utils/deviceChartHelpers";

type DeviceDataRecord = {
  ts?: string | number | Date;
  data?: Record<string, unknown>;
  seed?: Record<string, unknown>;
};

type ParsedDeviceDataRow = {
  ts: number;
  data: Record<string, unknown>;
  seed?: Record<string, unknown>;
};

type TimeWindow = { start: string; end: string; granularity: LineGranularity };

type UseDeviceChartDataParams = {
  deviceUid: string;
  filterMode: ChartFilterMode;
  rawTimestamp?: Date | null;
  getChartValue?: (field: string) => unknown;
  availableFields: string[];
  maxRawGapMs: number | null;
  rangePreset: ChartRangePreset;
  timeGranularity: LineGranularity;
  timeStart: string;
  timeEnd: string;
  rangeRefreshMs: number;
  getChartType?: (field: string) => DataFieldType;
  getChartMetric?: (field: string) => DataFieldMetric | string;
  getChartCases?: (field: string) => string[] | null | undefined;
  suspendLive?: boolean;
  suspendRange?: boolean;
};

const LINE_BUFFER_LIMIT = 20;

const toBucketEnd = (value: string, granularity: LineGranularity) => {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  const end = new Date(date.getTime());
  switch (granularity) {
    case "sec":
      end.setMilliseconds(999);
      return end;
    case "minute":
      end.setSeconds(59, 999);
      return end;
    case "hour":
      end.setMinutes(59, 59, 999);
      return end;
    case "day":
      end.setHours(23, 59, 59, 999);
      return end;
    case "week": {
      const day = end.getDay();
      const diffToMonday = (day + 6) % 7;
      const monday = new Date(end.getTime());
      monday.setDate(end.getDate() - diffToMonday);
      monday.setHours(0, 0, 0, 0);
      const sunday = new Date(monday.getTime());
      sunday.setDate(monday.getDate() + 6);
      sunday.setHours(23, 59, 59, 999);
      return sunday;
    }
    case "month": {
      const monthEnd = new Date(end.getFullYear(), end.getMonth() + 1, 0, 23, 59, 59, 999);
      return monthEnd;
    }
    case "year": {
      const yearEnd = new Date(end.getFullYear(), 11, 31, 23, 59, 59, 999);
      return yearEnd;
    }
    default:
      return end;
  }
};

const buildRangeWindow = (preset: ChartRangePreset) => {
  const end = new Date();
  const start = new Date(end.getTime());
  switch (preset) {
    case "last_1_min":
      start.setMinutes(start.getMinutes() - 1);
      break;
    case "last_1_hour":
      start.setHours(start.getHours() - 1);
      break;
    case "last_1_day":
      start.setDate(start.getDate() - 1);
      break;
    case "last_1_week":
      start.setDate(start.getDate() - 7);
      break;
    case "last_1_month":
      start.setMonth(start.getMonth() - 1);
      break;
    case "last_1_year":
      start.setFullYear(start.getFullYear() - 1);
      break;
    default:
      start.setHours(start.getHours() - 1);
  }
  return { start, end };
};

const parseApiTimestamp = (value: DeviceDataRecord["ts"]) => {
  if (value instanceof Date) {
    const time = value.getTime();
    return Number.isFinite(time) ? time : null;
  }
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return null;
    const hasTimezone = /([zZ]|[+-]\d{2}:?\d{2})$/.test(trimmed);
    const normalized = hasTimezone
      ? trimmed
      : `${trimmed.includes(" ") ? trimmed.replace(" ", "T") : trimmed}Z`;
    const parsed = new Date(normalized);
    const time = parsed.getTime();
    return Number.isFinite(time) ? time : null;
  }
  return null;
};

const normalizeCaseLabels = (value: string[] | null | undefined) =>
  Array.isArray(value) ? value.map((item) => String(item).trim()).filter(Boolean) : [];

const buildListCounts = (value: unknown): Record<string, number> => {
  if (value === null || value === undefined) return {};
  if (Array.isArray(value)) {
    return value.reduce<Record<string, number>>((acc, item) => {
      const key = String(item).trim();
      if (!key) return acc;
      acc[key] = (acc[key] ?? 0) + 1;
      return acc;
    }, {});
  }
  if (typeof value === "object") {
    return Object.entries(value as Record<string, unknown>).reduce<Record<string, number>>(
      (acc, [rawKey, rawValue]) => {
        const key = rawKey.trim();
        if (!key) return acc;
        const numeric = parseNumericValue(rawValue);
        acc[key] = numeric ?? 0;
        return acc;
      },
      {}
    );
  }
  const key = String(value).trim();
  return key ? { [key]: 1 } : {};
};

const buildZeroFilledList = (knownKeys: string[], value: unknown): Record<string, number> => {
  const zeroFilled = knownKeys.reduce<Record<string, number>>((acc, key) => {
    acc[key] = 0;
    return acc;
  }, {});
  const counts = buildListCounts(value);
  return { ...zeroFilled, ...counts };
};

const floorToSecond = (value: number) => Math.floor(value / 1000) * 1000;

const floorToGranularity = (value: number, granularity: LineGranularity) => {
  const date = new Date(value);
  switch (granularity) {
    case "sec":
      date.setMilliseconds(0);
      break;
    case "minute":
      date.setSeconds(0, 0);
      break;
    case "hour":
      date.setMinutes(0, 0, 0);
      break;
    case "day":
      date.setHours(0, 0, 0, 0);
      break;
    case "week":
      date.setDate(date.getDate() - date.getDay());
      date.setHours(0, 0, 0, 0);
      break;
    case "month":
      date.setDate(1);
      date.setHours(0, 0, 0, 0);
      break;
    case "year":
      date.setMonth(0, 1);
      date.setHours(0, 0, 0, 0);
      break;
  }
  return date.getTime();
};

const advanceGranularity = (value: number, granularity: LineGranularity) => {
  const date = new Date(value);
  switch (granularity) {
    case "sec": date.setSeconds(date.getSeconds() + 1); break;
    case "minute": date.setMinutes(date.getMinutes() + 1); break;
    case "hour": date.setHours(date.getHours() + 1); break;
    case "day": date.setDate(date.getDate() + 1); break;
    case "week": date.setDate(date.getDate() + 7); break;
    case "month": date.setMonth(date.getMonth() + 1); break;
    case "year": date.setFullYear(date.getFullYear() + 1); break;
  }
  return date.getTime();
};

const processHistoricalRows = (
  rows: ParsedDeviceDataRow[],
  availableFields: string[],
  getFieldType?: (field: string) => DataFieldType,
  getFieldMetric?: (field: string) => DataFieldMetric | string,
  getFieldCases?: (field: string) => string[] | null | undefined,
  window?: TimeWindow | null
) => {
  const stateSeed: Record<string, unknown> = {};
  const listKeys = new Map<string, Set<string>>();
  const countFields = new Set(
    availableFields.filter((field) => {
      const fieldType = getFieldType?.(field);
      const fieldMetric = getFieldMetric?.(field);
      return (fieldType === "text" || fieldType === "boolean") && fieldMetric === "count";
    })
  );

  rows.forEach((row) => {
    const seed = row.seed;
    if (seed && typeof seed === "object") {
      Object.entries(seed).forEach(([field, value]) => {
        const fieldType = getFieldType?.(field);
        const fieldMetric = getFieldMetric?.(field);
        if (
          (fieldType === "number" && fieldMetric === "last_value") ||
          (fieldType === "text" && fieldMetric !== "count") ||
          (fieldType === "boolean" && fieldMetric !== "count") ||
          (fieldType === "list" && fieldMetric === "latest_list")
        ) {
          stateSeed[field] = value;
        }
      });
    }

    availableFields.forEach((field) => {
      if (getFieldType?.(field) !== "list") return;
      const keys = listKeys.get(field) ?? new Set<string>();
      normalizeCaseLabels(getFieldCases?.(field)).forEach((key) => keys.add(key));
      Object.keys(buildListCounts(row.data[field])).forEach((key) => keys.add(key));
      listKeys.set(field, keys);
    });
  });

  const rowsToProcess =
    window?.granularity === "sec"
      ? (() => {
          const startMs = new Date(window.start).getTime();
          const endMs = new Date(window.end).getTime();
          if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs < startMs) {
            return rows;
          }

          const normalizedStart = floorToSecond(startMs);
          const requestedEnd = floorToSecond(endMs);
          const rowMap = new Map<number, ParsedDeviceDataRow>();

          rows.forEach((row) => {
            const bucketTs = floorToSecond(row.ts);
            const existing = rowMap.get(bucketTs);
            if (existing) {
              existing.data = { ...existing.data, ...row.data };
              if (row.seed) {
                existing.seed = { ...(existing.seed ?? {}), ...row.seed };
              }
              return;
            }
            rowMap.set(bucketTs, {
              ts: bucketTs,
              data: { ...row.data },
              seed: row.seed ? { ...row.seed } : undefined,
            });
          });

          const rowBuckets = Array.from(rowMap.keys());
          if (!rowBuckets.length) return [];

          const normalizedEnd = Math.min(requestedEnd, Math.max(...rowBuckets));
          if (normalizedEnd < normalizedStart) return [];

          const denseRows: ParsedDeviceDataRow[] = [];
          for (let ts = normalizedStart; ts <= normalizedEnd; ts += 1000) {
            const existing = rowMap.get(ts);
            const nextData: Record<string, unknown> = existing ? { ...existing.data } : {};

            countFields.forEach((field) => {
              if (nextData[field] === undefined || nextData[field] === null) {
                nextData[field] = {};
              }
            });

            denseRows.push({
              ts,
              data: nextData,
              seed: existing?.seed,
            });
          }

          return denseRows;
        })()
      : rows;

  const lastState = new Map<string, unknown>(Object.entries(stateSeed));
  return rowsToProcess.map((row, index) => {
    const nextData: Record<string, unknown> = { ...row.data };

    availableFields.forEach((field) => {
      const fieldType = getFieldType?.(field);
      const fieldMetric = getFieldMetric?.(field);

      if (fieldType === "number") {
        const current = nextData[field];

        // last_value and ratio use the latest real reading, but only last_value carries it forward.
        if (fieldMetric === "last_value" || fieldMetric === "ratio") {
          if (current === undefined || current === null) {
            if (fieldMetric === "last_value" && lastState.has(field)) {
              nextData[field] = lastState.get(field);
            }
          } else {
            lastState.set(field, current);
          }
          if (fieldMetric === "ratio" && (current === undefined || current === null)) {
            nextData[field] = 0;
            nextData[`${field}__missing`] = true;
          } else if (fieldMetric === "ratio") {
            nextData[`${field}__missing`] = false;
          }
          return;
        }

        // Other number metrics (average, sum, min, max, etc.)
        // should be 0 when there is no value in the bucket.
        if (current === undefined || current === null) {
          nextData[field] = 0;
        }

        return;
      }

      if (fieldType === "text" || fieldType === "boolean") {
        if (fieldMetric !== "count") {
          const current = nextData[field];

          if (current === undefined || current === null) {
            if (lastState.has(field)) {
              nextData[field] = lastState.get(field);
            }
            return;
          }

          lastState.set(field, current);
        }

        return;
      }

      if (fieldType === "list") {
        const knownKeys = Array.from(listKeys.get(field) ?? []);

        if (getFieldMetric?.(field) === "latest_list") {
          const current = nextData[field];

          if (current === undefined || current === null) {
            if (lastState.has(field)) {
              nextData[field] = lastState.get(field);
            }
          } else {
            lastState.set(field, current);
          }
        }

        nextData[field] = buildZeroFilledList(knownKeys, nextData[field]);
      }
    });

    const nextRow: ParsedDeviceDataRow = {
      ts: row.ts,
      data: nextData,
    };
    if (index === 0 && Object.keys(stateSeed).length) {
      nextRow.seed = stateSeed;
    }
    return nextRow;
  });
};

export const useDeviceChartData = ({
  deviceUid,
  filterMode,
  rawTimestamp,
  getChartValue,
  availableFields,
  maxRawGapMs,
  rangePreset,
  timeGranularity,
  timeStart,
  timeEnd,
  rangeRefreshMs,
  getChartType,
  getChartMetric,
  getChartCases,
  suspendLive = false,
  suspendRange = false,
}: UseDeviceChartDataParams) => {
  const [rawSeries, setRawSeries] = useState<Array<{ ts: number; data: Record<string, unknown> }>>(
    []
  );
  const [filteredRawData, setFilteredRawData] = useState<
    Array<{ ts: number; data: Record<string, unknown> }>
  >([]);
  const [filteredLatestValues, setFilteredLatestValues] = useState<Record<string, unknown>>({});
  const [rangeRefreshToken, setRangeRefreshToken] = useState(0);
  const getChartTypeRef = useRef(getChartType);
  const getChartMetricRef = useRef(getChartMetric);
  const getChartCasesRef = useRef(getChartCases);

  useEffect(() => {
    getChartTypeRef.current = getChartType;
  }, [getChartType]);

  useEffect(() => {
    getChartMetricRef.current = getChartMetric;
  }, [getChartMetric]);

  useEffect(() => {
    getChartCasesRef.current = getChartCases;
  }, [getChartCases]);

  const fieldConfigKey = useMemo(
    () =>
      JSON.stringify(
        availableFields.map((field) => ({
          field,
          type: getChartType?.(field) ?? null,
          metric: getChartMetric?.(field) ?? null,
          cases: normalizeCaseLabels(getChartCases?.(field)),
        }))
      ),
    [availableFields, getChartCases, getChartMetric, getChartType]
  );

  useEffect(() => {
    if (suspendLive) return;
    if (!rawTimestamp || filterMode !== "raw" || !getChartValue) return;
    const timestamp = rawTimestamp.getTime();
    if (!Number.isFinite(timestamp)) return;
    if (!availableFields.length) return;
    const rowData: Record<string, unknown> = {};
    let hasValue = false;
    availableFields.forEach((field) => {
      const value = getChartValue(field);
      if (value === undefined || value === null) {
        if (
          getChartTypeRef.current?.(field) === "number" &&
          getChartMetricRef.current?.(field) === "ratio"
        ) {
          rowData[field] = null;
          rowData[`${field}__missing`] = true;
          hasValue = true;
          return;
        }
        if (getChartTypeRef.current?.(field) === "list") {
          rowData[field] = {};
          hasValue = true;
        }
        return;
      }
      rowData[field] = value;
      if (
        getChartTypeRef.current?.(field) === "number" &&
        getChartMetricRef.current?.(field) === "ratio"
      ) {
        rowData[`${field}__missing`] = false;
      }
      hasValue = true;
    });
    if (!hasValue) return;
    setRawSeries((prev) => {
      let next = prev;
      if (prev.length && maxRawGapMs !== null) {
        const lastTs = prev[prev.length - 1]?.ts;
        if (Number.isFinite(lastTs) && timestamp - lastTs > maxRawGapMs) {
          next = [];
        }
      }
      if (next.length && next[next.length - 1].ts === timestamp) {
        next = [...next.slice(0, -1), { ts: timestamp, data: rowData }];
      } else {
        next = [...next, { ts: timestamp, data: rowData }];
      }
      if (next.length > LINE_BUFFER_LIMIT) {
        next = next.slice(next.length - LINE_BUFFER_LIMIT);
      }
      return next;
    });
  }, [rawTimestamp, filterMode, getChartValue, availableFields, maxRawGapMs, suspendLive]);

  useEffect(() => {
    if (filterMode === "raw") return;
    setRawSeries([]);
  }, [filterMode]);

  const rangeWindow = useMemo<TimeWindow | null>(() => {
    if (filterMode !== "range") return null;
    const window = buildRangeWindow(rangePreset);
    return {
      start: window.start.toISOString(),
      end: window.end.toISOString(),
      granularity: getRangeGranularity(rangePreset),
    };
  }, [filterMode, rangePreset, rangeRefreshToken]);

  const customWindow = useMemo<TimeWindow | "invalid" | null>(() => {
    if (filterMode !== "custom") return null;
    const startIso = toCustomRangeInputIso(timeStart, timeGranularity);
    const endIso = toCustomRangeInputIso(timeEnd, timeGranularity, { end: true });
    if (!startIso || !endIso) return "invalid";
    const startTime = new Date(startIso).getTime();
    const endTime = new Date(endIso).getTime();
    if (!Number.isFinite(startTime) || !Number.isFinite(endTime)) return "invalid";
    if (startTime > endTime) return "invalid";
    const maxCustomRangeEnd = getCustomRangeLimitEnd(startTime, timeGranularity);
    if (maxCustomRangeEnd !== null && endTime > maxCustomRangeEnd) return "invalid";
    return { start: startIso, end: endIso, granularity: timeGranularity };
  }, [filterMode, timeStart, timeEnd, timeGranularity]);

  useEffect(() => {
    if (filterMode === "raw") {
      setFilteredRawData([]);
      setFilteredLatestValues({});
      return;
    }
    if (filterMode === "range" && suspendRange) {
      return;
    }
    if (!deviceUid) {
      setFilteredRawData([]);
      setFilteredLatestValues({});
      return;
    }

    let cancelled = false;
    const nowTime = Date.now();
    const params: { start?: string; end?: string; granularity?: string; tz_offset?: number } = {};

    if (filterMode === "range") {
      if (!rangeWindow) {
        setFilteredRawData([]);
        setFilteredLatestValues({});
        return;
      }
      params.start = rangeWindow.start;
      params.end = rangeWindow.end;
      params.granularity = rangeWindow.granularity;
    } else if (filterMode === "custom") {
      if (!customWindow || customWindow === "invalid") {
        setFilteredRawData([]);
        setFilteredLatestValues({});
        return;
      }
      params.start = customWindow.start;
      params.end = customWindow.end;
      params.granularity = customWindow.granularity;
    }

    if (params.end && params.granularity) {
      const endBucket = toBucketEnd(params.end, params.granularity as LineGranularity);
      if (endBucket) {
        params.end = endBucket.toISOString();
      }
    }
    params.tz_offset = new Date().getTimezoneOffset();
    if (params.end) {
      const endTime = new Date(params.end).getTime();
      if (Number.isFinite(endTime) && endTime > nowTime) {
        params.end = new Date(nowTime).toISOString();
      }
    }

    devicesApi
      .data(deviceUid, params)
      .then((rows) => {
        if (cancelled) return;
        const records = Array.isArray(rows) ? (rows as DeviceDataRecord[]) : [];
        const parsedRows: ParsedDeviceDataRow[] = [];
        records.forEach((row) => {
          const ts = parseApiTimestamp(row.ts);
          if (ts === null || ts > nowTime) return;
          const data = row.data && typeof row.data === "object" ? row.data : {};
          const seed = row.seed && typeof row.seed === "object" ? row.seed : undefined;
          parsedRows.push({ ts, data, seed });
        });

        const orderedRows = [...parsedRows].sort((a, b) => a.ts - b.ts);
        const historicalWindow =
          rangeWindow ?? (customWindow && customWindow !== "invalid" ? customWindow : null);

        const processedRows = processHistoricalRows(
          orderedRows,
          availableFields,
          getChartTypeRef.current,
          getChartMetricRef.current,
          getChartCasesRef.current,
          historicalWindow
        );
        const hasRatioField = availableFields.some(
          (field) =>
            getChartTypeRef.current?.(field) === "number" &&
            getChartMetricRef.current?.(field) === "ratio"
        );
        const rowsWithRatioBuckets =
          hasRatioField && historicalWindow
            ? (() => {
                const start = new Date(historicalWindow.start).getTime();
                const end = new Date(historicalWindow.end).getTime();
                if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) {
                  return processedRows;
                }
                const step = historicalWindow.granularity;
                const startBucket = floorToGranularity(start, step);
                const endBucket = floorToGranularity(end, step);
                const rowByTs = new Map<number, ParsedDeviceDataRow>();
                processedRows.forEach((row) => {
                  const bucketTs = floorToGranularity(row.ts, step);
                  const existing = rowByTs.get(bucketTs);
                  rowByTs.set(bucketTs, {
                    ts: bucketTs,
                    data: { ...(existing?.data ?? {}), ...row.data },
                    seed: row.seed ? { ...(existing?.seed ?? {}), ...row.seed } : existing?.seed,
                  });
                });
                const denseRows: ParsedDeviceDataRow[] = [];
                for (let ts = startBucket; ts <= endBucket; ) {
                  const existing = rowByTs.get(ts);
                  const data = { ...(existing?.data ?? {}) };
                  availableFields.forEach((field) => {
                    if (
                      getChartTypeRef.current?.(field) === "number" &&
                      getChartMetricRef.current?.(field) === "ratio" &&
                      (data[field] === null || data[field] === undefined)
                    ) {
                      data[field] = 0;
                      data[`${field}__missing`] = true;
                    }
                  });
                  denseRows.push({ ts, data, seed: existing?.seed });
                  const nextTs = advanceGranularity(ts, step);
                  if (nextTs <= ts) break;
                  ts = nextTs;
                }
                return denseRows;
              })()
            : processedRows;
        const chartRows = rowsWithRatioBuckets.map((row) => {
          const data = { ...row.data };
          availableFields.forEach((field) => {
            if (
              getChartTypeRef.current?.(field) === "number" &&
              getChartMetricRef.current?.(field) === "ratio" &&
              (data[field] === null || data[field] === undefined)
            ) {
              data[field] = 0;
            }
          });
          return { ...row, data };
        });
        const latestValues: Record<string, unknown> = {};
        for (let i = chartRows.length - 1; i >= 0; i -= 1) {
          const row = chartRows[i];
          Object.entries(row.data).forEach(([key, value]) => {
            if (key in latestValues) return;
            const numeric = parseNumericValue(value);
            if (numeric !== null) {
              latestValues[key] = numeric;
              return;
            }
            if (
              typeof value === "string" ||
              typeof value === "number" ||
              typeof value === "boolean"
            ) {
              latestValues[key] = value;
              return;
            }
            const fieldType = getChartTypeRef.current?.(key);
            const fieldMetric = getChartMetricRef.current?.(key);
            if (
              (fieldType === "list" || fieldMetric === "count") &&
              (Array.isArray(value) || (value && typeof value === "object"))
            ) {
              latestValues[key] = value;
            }
          });
        }
        setFilteredRawData(chartRows.map(({ ts, data }) => ({ ts, data })));
        setFilteredLatestValues(latestValues);
      })
      .catch(() => {
        if (cancelled) return;
        setFilteredRawData([]);
        setFilteredLatestValues({});
      });

    return () => {
      cancelled = true;
    };
  }, [deviceUid, filterMode, rangeWindow, customWindow, availableFields, fieldConfigKey]);

  useEffect(() => {
    if (filterMode !== "range") return;
    if (suspendRange) return;
    if (!deviceUid) return;
    if (!Number.isFinite(rangeRefreshMs) || rangeRefreshMs <= 0) return;
    const intervalId = window.setInterval(() => {
      setRangeRefreshToken((prev) => prev + 1);
    }, rangeRefreshMs);
    return () => window.clearInterval(intervalId);
  }, [filterMode, deviceUid, rangeRefreshMs, suspendRange]);

  return { rawSeries, filteredRawData, filteredLatestValues };
};
