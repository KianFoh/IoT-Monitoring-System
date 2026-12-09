import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/Button/Button";
import { Input } from "@/components/Input/Input";
import { Modal } from "@/components/Modal/Modal";
import DropdownSelect from "../DropdownSelect/DropdownSelect";
import { devicesApi } from "../../api/devicesApi";
import type { LineGranularity } from "./types/deviceDataChartTypes";
import formStyles from "../DashboardForm/DashboardForm.module.css";
import styles from "./DeviceDataExportModal.module.css";

const GRANULARITY_OPTIONS: Array<{ value: "raw" | LineGranularity; label: string }> = [
  { value: "raw", label: "Raw data" },
  { value: "sec", label: "Second" },
  { value: "minute", label: "Minute" },
  { value: "hour", label: "Hour" },
  { value: "day", label: "Day" },
  { value: "week", label: "Week" },
  { value: "month", label: "Month" },
  { value: "year", label: "Year" },
];

const formatUtcOffset = (minutesEastOfUtc: number) => {
  const sign = minutesEastOfUtc >= 0 ? "+" : "-";
  const absoluteMinutes = Math.abs(minutesEastOfUtc);
  const hours = String(Math.floor(absoluteMinutes / 60)).padStart(2, "0");
  const minutes = String(absoluteMinutes % 60).padStart(2, "0");
  return `UTC${sign}${hours}:${minutes}`;
};

const UTC_OFFSET_OPTIONS = Array.from({ length: 105 }, (_, index) => {
  const minutesEastOfUtc = -12 * 60 + index * 15;
  return { value: String(minutesEastOfUtc), label: formatUtcOffset(minutesEastOfUtc) };
});

const MAX_RANGE_MS: Record<string, number> = {
  raw: 24 * 60 * 60 * 1000,
  sec: 24 * 60 * 60 * 1000,
  minute: 31 * 24 * 60 * 60 * 1000,
  hour: 3653 * 24 * 60 * 60 * 1000,
  day: 3653 * 24 * 60 * 60 * 1000,
  week: 3653 * 24 * 60 * 60 * 1000,
  month: 3653 * 24 * 60 * 60 * 1000,
  year: 3653 * 24 * 60 * 60 * 1000,
};

const toLocalDateTimeInput = (date: Date) => {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours()
  )}:${pad(date.getMinutes())}`;
};

const wallTimeToUtcIso = (value: string, minutesEastOfUtc: number) => {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value);
  if (!match) return "";
  const [, year, month, day, hour, minute] = match;
  const wallTimeAsUtc = Date.UTC(
    Number(year),
    Number(month) - 1,
    Number(day),
    Number(hour),
    Number(minute)
  );
  return new Date(wallTimeAsUtc - minutesEastOfUtc * 60_000).toISOString();
};

type DeviceDataExportModalProps = {
  isOpen: boolean;
  disabled?: boolean;
  deviceUid: string;
  fields: string[];
  getFieldLabel?: (field: string) => string;
  initialGranularity?: LineGranularity;
  onClose: () => void;
};

export function DeviceDataExportModal({
  isOpen,
  disabled,
  deviceUid,
  fields,
  getFieldLabel,
  initialGranularity = "minute",
  onClose,
}: DeviceDataExportModalProps) {
  const [granularity, setGranularity] = useState<"raw" | LineGranularity>(initialGranularity);
  const [utcOffsetMinutes, setUtcOffsetMinutes] = useState(() =>
    String(-new Date().getTimezoneOffset())
  );
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [selectedFields, setSelectedFields] = useState<string[]>(fields);
  const [downloading, setDownloading] = useState(false);
  const [downloadProgress, setDownloadProgress] = useState<number | null>(null);
  const [downloadComplete, setDownloadComplete] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!isOpen) return;
    const now = new Date();
    setGranularity(initialGranularity);
    setUtcOffsetMinutes(String(-now.getTimezoneOffset()));
    setEnd(toLocalDateTimeInput(now));
    setStart(toLocalDateTimeInput(new Date(now.getTime() - 60 * 60 * 1000)));
    setSelectedFields(fields);
    setError(null);
    setDownloadProgress(null);
    setDownloadComplete(false);
  }, [isOpen, initialGranularity, fields]);

  const selectedRangeMs = useMemo(() => {
    if (!start || !end) return null;
    const startMs = new Date(start).getTime();
    const endMs = new Date(end).getTime();
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs < startMs) return null;
    return endMs - startMs;
  }, [start, end]);

  const rangeError = useMemo(() => {
    if (!start || !end) return "Choose both a start and end time.";
    if (selectedRangeMs === null) return "End time must be after start time.";
    if (selectedRangeMs > MAX_RANGE_MS[granularity]) {
      if (granularity === "raw" || granularity === "sec") {
        return "Raw and second exports are limited to a 1 day range.";
      }
      if (granularity === "minute") return "Minute exports are limited to a 31 day range.";
      return "This granularity supports ranges up to 10 years.";
    }
    return null;
  }, [start, end, selectedRangeMs, granularity]);

  const toggleField = (field: string) => {
    setSelectedFields((current) =>
      current.includes(field) ? current.filter((item) => item !== field) : [...current, field]
    );
  };

  const handleDownload = async () => {
    if (rangeError || !selectedFields.length || !deviceUid) return;
    setDownloading(true);
    setDownloadProgress(null);
    setDownloadComplete(false);
    setError(null);
    try {
      const blob = await devicesApi.exportData(deviceUid, {
        start: wallTimeToUtcIso(start, Number(utcOffsetMinutes)),
        end: wallTimeToUtcIso(end, Number(utcOffsetMinutes)),
        granularity,
        fields: selectedFields,
        tz_offset: -Number(utcOffsetMinutes),
      }, (event) => {
        if (event.total && event.total > 0) {
          setDownloadProgress(Math.min(100, Math.round((event.loaded / event.total) * 100)));
        }
      });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `device_${deviceUid}_${granularity}_export.csv`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setDownloadComplete(true);
    } catch (caught) {
      const responseData = (caught as { response?: { data?: unknown } })?.response?.data;
      if (responseData instanceof Blob) {
        try {
          const parsed = JSON.parse(await responseData.text()) as { detail?: string };
          setError(parsed.detail || "Could not export device data.");
        } catch {
          setError("Could not export device data.");
        }
      } else if (typeof responseData === "string") {
        setError(responseData);
      } else {
        setError("Could not export device data. Please try again.");
      }
    } finally {
      setDownloading(false);
    }
  };

  const isDisabled = Boolean(disabled || downloading);

  return (
    <Modal
      isOpen={isOpen}
      onClose={downloading ? () => undefined : onClose}
      title="Export device data"
      className={styles["device-export-modal"]}
      footer={
        <div className={styles["device-export-actions"]}>
          <Button variant="cancel" onClick={onClose} disabled={downloading}>
            Cancel
          </Button>
          <Button
            onClick={handleDownload}
            disabled={isDisabled || Boolean(rangeError) || !selectedFields.length || !deviceUid}
            isLoading={downloading}
          >
            Download CSV
          </Button>
        </div>
      }
    >
      <div className={formStyles["dashboard-modal-form"]}>
        <div className={styles["device-export-time-row"]}>
          <DropdownSelect
            id="device-export-granularity"
            label="Granularity"
            value={granularity}
            options={GRANULARITY_OPTIONS}
            onChange={(value) => setGranularity(value as "raw" | LineGranularity)}
            disabled={isDisabled}
          />
          <DropdownSelect
            id="device-export-timezone"
            label="Time zone"
            value={utcOffsetMinutes}
            options={UTC_OFFSET_OPTIONS}
            onChange={setUtcOffsetMinutes}
            disabled={isDisabled}
          />
        </div>
        <div className={styles["device-export-time-row"]}>
          <Input
            id="device-export-start"
            label="Start time"
            type="datetime-local"
            value={start}
            onChange={(event) => setStart(event.target.value)}
            disabled={isDisabled}
          />
          <Input
            id="device-export-end"
            label="End time"
            type="datetime-local"
            value={end}
            onChange={(event) => setEnd(event.target.value)}
            disabled={isDisabled}
          />
        </div>
        {rangeError && <p className={formStyles["dashboard-modal-error"]}>{rangeError}</p>}
        <div className={styles["device-export-fields-header"]}>
          <span className={formStyles["dashboard-modal-label"]}>Data fields</span>
          <div>
            <button type="button" onClick={() => setSelectedFields(fields)} disabled={isDisabled}>
              Select all
            </button>
            <button type="button" onClick={() => setSelectedFields([])} disabled={isDisabled}>
              Clear
            </button>
          </div>
        </div>
        <div className={styles["device-export-fields"]}>
          {fields.length ? (
            fields.map((field) => (
              <label key={field} className={styles["device-export-field"]}>
                <input
                  type="checkbox"
                  checked={selectedFields.includes(field)}
                  onChange={() => toggleField(field)}
                  disabled={isDisabled}
                />
                <span>{getFieldLabel?.(field)?.trim() || field}</span>
              </label>
            ))
          ) : (
            <p className={styles["device-export-empty"]}>No configured data fields to export.</p>
          )}
        </div>
        {!selectedFields.length && fields.length > 0 && (
          <p className={formStyles["dashboard-modal-error"]}>Select at least one data field.</p>
        )}
        {error && <p className={formStyles["dashboard-modal-error"]}>{error}</p>}
        {(downloading || downloadComplete) && (
          <div className={styles["device-export-progress"]} role="status" aria-live="polite">
            <span>{downloading ? "Preparing and downloading CSV…" : "CSV downloaded."}</span>
            {downloading && (
              <div className={styles["device-export-progress-track"]}>
                <div
                  className={`${styles["device-export-progress-bar"]} ${
                    downloadProgress === null ? styles["device-export-progress-indeterminate"] : ""
                  }`}
                  style={downloadProgress === null ? undefined : { width: `${downloadProgress}%` }}
                />
              </div>
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}
