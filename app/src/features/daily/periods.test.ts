import { describe, expect, it } from 'vitest';
import type { HourlyWeather } from '../../lib/types';
import { groupHours, periodOf } from './periods';

const hour = (time: string) => ({ time }) as HourlyWeather;

describe('daily forecast periods', () => {
  it('names the part of the day', () => {
    expect(['2027-01-01T03:00', '2027-01-01T06:00', '2027-01-01T12:00', '2027-01-01T23:00'].map(periodOf)).toEqual([
      'night',
      'morning',
      'afternoon',
      'evening',
    ]);
  });

  it('groups 24 hours from 08:00 into the parts of today and tomorrow', () => {
    const hours = Array.from({ length: 24 }, (_, i) => {
      const h = (8 + i) % 24;
      const day = 8 + i < 24 ? '01' : '02';
      return hour(`2027-01-${day}T${String(h).padStart(2, '0')}:00`);
    });
    const groups = groupHours(hours);
    expect(groups.map((g) => `${g.date.slice(8)} ${g.period} ${g.hours.length}`)).toEqual([
      '01 morning 4',
      '01 afternoon 6',
      '01 evening 6',
      '02 night 6',
      '02 morning 2',
    ]);
  });
});
