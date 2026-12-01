import { useCallback, useEffect, useRef, useState } from 'react';
import type { ScreenProps } from '../types';
import { api } from '../../lib/api';
import { fmtNumber, fmtTemp, hourOf } from '../../lib/format';
import { fmt, useLang, useStrings } from '../../lib/i18n';
import { tierColor } from '../../lib/scoring';
import type { DailyForecastLineKind, DailyForecastPage, HourlyWeather } from '../../lib/types';
import { useAuth } from '../../state/auth';
import { Icon, type IconName } from '../../ui/icons';
import { Banner, Button, Card, cx, SectionLabel, Skeleton } from '../../ui/primitives';
import { WeatherIcon } from '../../ui/WeatherIcon';
import { groupHours } from './periods';
import { S_DAILY } from './strings';
import './daily.css';

// The page a tap on the daily forecast push opens (#/prognoza): the same
// sentences as the notification, then the 24 hours they speak about, by part
// of the day. The server works both out from one forecast (GET /daily-forecast).

const LINE_ICONS: Record<DailyForecastLineKind, IconName> = {
  temperature: 'thermo',
  precipitation: 'drop',
  wind: 'wind',
  road: 'road',
  ride: 'bike',
};

/** Opened again after this long, the page asks for a fresh forecast. */
const STALE_MS = 10 * 60 * 1000;

type State =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'error' }
  | { kind: 'done'; page: DailyForecastPage; at: number };

export default function DailyForecastScreen({ active }: ScreenProps) {
  const s = useStrings(S_DAILY);
  const { token, status, handleAuthError } = useAuth();
  const [state, setState] = useState<State>({ kind: 'idle' });
  const abortRef = useRef<AbortController | null>(null);

  const load = useCallback(() => {
    if (!token) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setState((prev) => (prev.kind === 'done' ? prev : { kind: 'loading' }));
    api
      .dailyForecast(token, ctrl.signal)
      .then((page) => {
        if (!ctrl.signal.aborted) setState({ kind: 'done', page, at: Date.now() });
      })
      .catch((err: unknown) => {
        if (ctrl.signal.aborted) return;
        console.warn('[daily] forecast failed', err);
        handleAuthError(err);
        setState({ kind: 'error' });
      });
  }, [token, handleAuthError]);

  useEffect(() => {
    if (!active || !token) return;
    if (state.kind === 'idle' || (state.kind === 'done' && Date.now() - state.at > STALE_MS)) load();
  }, [active, token, state, load]);

  useEffect(() => () => abortRef.current?.abort(), []);

  const page = state.kind === 'done' ? state.page : null;

  return (
    <div className="screen daily" hidden={!active}>
      <header className="daily-head">
        <h1 className="daily-head__title num">{s.title}</h1>
        {page?.status === 'ok' && (
          <p className="daily-head__sub">
            {page.city}
            {page.local_time ? ` · ${fmt(s.updated, { time: hourOf(page.local_time) })}` : ''}
          </p>
        )}
      </header>

      {status === 'anonymous' && (
        <Card className="daily-card">
          <p>{s.signedOut}</p>
          <Button variant="primary" full icon="user" onClick={() => (window.location.hash = '#/eu')}>
            {s.signIn}
          </Button>
        </Card>
      )}

      {status !== 'anonymous' && (state.kind === 'idle' || state.kind === 'loading') && <DailySkeleton />}

      {state.kind === 'error' && (
        <Banner tone="error" icon="alert" action={<Button onClick={load}>{s.retry}</Button>}>
          {s.failed}
        </Banner>
      )}

      {page && page.status !== 'ok' && (
        <Card className="daily-card">
          <p>{page.status === 'missing_home_location' ? s.noLocation : page.status === 'unavailable' ? s.unavailable : s.noData}</p>
          <Button full icon="settings" onClick={() => (window.location.hash = '#/eu')}>
            {s.settings}
          </Button>
        </Card>
      )}

      {page?.status === 'ok' && <Forecast page={page} onRefresh={load} />}
    </div>
  );
}

function Forecast({ page, onRefresh }: { page: DailyForecastPage; onRefresh: () => void }) {
  const s = useStrings(S_DAILY);
  const groups = groupHours(page.hours ?? []);
  const firstDate = page.hours?.[0]?.time.slice(0, 10);
  return (
    <>
      <Card className="daily-card">
        <ul className="daily-lines">
          {(page.sentences ?? []).map((line) => (
            <li key={line.text} className={cx('daily-line', `daily-line--${line.kind}`)}>
              <Icon name={LINE_ICONS[line.kind] ?? 'info'} size={20} />
              <span>{line.text}</span>
            </li>
          ))}
        </ul>
      </Card>

      {groups.length > 0 && (
        <section className="daily-hours" aria-labelledby="daily-hours-title">
          <SectionLabel id="daily-hours-title">{s.hoursTitle}</SectionLabel>
          <Card className="daily-table-card">
            <table className="daily-table">
              <thead>
                <tr>
                  <th scope="col">{s.colHour}</th>
                  <th scope="col" aria-label="" />
                  <th scope="col">{s.colTemp}</th>
                  <th scope="col">{s.colRain}</th>
                  <th scope="col">{s.colGust}</th>
                  <th scope="col" className="daily-table__score">
                    {s.colScore}
                  </th>
                </tr>
              </thead>
              {groups.map((group) => (
                <tbody key={`${group.date}-${group.period}`}>
                  <tr className="daily-table__group">
                    <th scope="rowgroup" colSpan={6}>
                      {s[group.period]}
                      {group.date !== firstDate ? ` · ${s.tomorrow}` : ''}
                    </th>
                  </tr>
                  {group.hours.map((hour) => (
                    <HourRow key={hour.time} hour={hour} />
                  ))}
                </tbody>
              ))}
            </table>
          </Card>
        </section>
      )}

      <div className="daily-actions">
        <Button full icon="sun" onClick={() => (window.location.hash = '#/acum')}>
          {s.full}
        </Button>
        <Button full variant="ghost" icon="refresh" onClick={onRefresh}>
          {s.refresh}
        </Button>
      </div>
    </>
  );
}

function HourRow({ hour }: { hour: HourlyWeather }) {
  const s = useStrings(S_DAILY);
  const lang = useLang();
  const p = Math.round(hour.precipitation_probability ?? 0);
  const mm = Math.max(0, hour.precipitation_mm ?? 0);
  const feelsGap = hour.feels_like != null && hour.temperature != null && hour.temperature - hour.feels_like >= 3;
  return (
    <tr className={cx(hour.is_day === false && 'daily-table__night')}>
      <th scope="row" className="num">
        {hourOf(hour.time)}
      </th>
      <td>
        <WeatherIcon code={hour.weather_code} isDay={hour.is_day} size={22} />
      </td>
      <td className="num">
        {fmtTemp(hour.temperature, lang)}
        {feelsGap && <span className="daily-table__sub">{fmt(s.feels, { t: fmtTemp(hour.feels_like, lang) })}</span>}
      </td>
      <td className="num">
        {p === 0 && mm < 0.05 ? (
          <span className="daily-table__dry">{s.dry}</span>
        ) : (
          <>
            {`${p}%`}
            {mm >= 0.05 && <span className="daily-table__sub">{`${fmtNumber(mm, lang, 1)} mm`}</span>}
          </>
        )}
      </td>
      <td className="num">{fmtNumber(hour.wind_gusts_kmh, lang)}</td>
      <td className="num daily-table__score" style={{ color: tierColor(hour.moto_score) }}>
        {hour.moto_score ?? '–'}
      </td>
    </tr>
  );
}

function DailySkeleton() {
  return (
    <Card className="daily-card">
      <Skeleton height={18} />
      <Skeleton height={18} width="85%" />
      <Skeleton height={18} width="70%" />
      <Skeleton height={18} width="90%" />
    </Card>
  );
}
