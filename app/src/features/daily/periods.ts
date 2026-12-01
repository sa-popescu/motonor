import type { HourlyWeather } from '../../lib/types';

export type Period = 'night' | 'morning' | 'afternoon' | 'evening';

export interface HourGroup {
  period: Period;
  /** Local date of the group's hours, "YYYY-MM-DD". */
  date: string;
  hours: HourlyWeather[];
}

/** Night 00–05, morning 06–11, afternoon 12–17, evening 18–23 (local time). */
export function periodOf(localIso: string): Period {
  const hour = Number(localIso.slice(11, 13));
  if (hour < 6) return 'night';
  if (hour < 12) return 'morning';
  if (hour < 18) return 'afternoon';
  return 'evening';
}

/** Consecutive hours of the same part of the same day, in order. */
export function groupHours(hours: readonly HourlyWeather[]): HourGroup[] {
  const groups: HourGroup[] = [];
  for (const hour of hours) {
    const period = periodOf(hour.time);
    const date = hour.time.slice(0, 10);
    const last = groups[groups.length - 1];
    if (last && last.period === period && last.date === date) last.hours.push(hour);
    else groups.push({ period, date, hours: [hour] });
  }
  return groups;
}
