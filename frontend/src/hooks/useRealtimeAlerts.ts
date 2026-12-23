// ============================================================
// GouNandi AI — Real-Time Heat & Health Alert Stream Hook (SSE + Fallback Sync)
// ============================================================

import { useEffect, useRef, useCallback } from 'react';
import { useAppStore } from '../store/appStore';
import { useAuthStore } from '../store/authStore';
import { getEffectiveApiBaseUrl } from '../services/apiClient';
import { alertsService } from '../services/alerts';
import { LivestockAlert } from '../types/alerts';

const DISMISSED_STORAGE_KEY = 'gounandi_dismissed_alert_ids';

function loadDismissedIds(): Set<string> {
  if (typeof sessionStorage === 'undefined') return new Set();
  try {
    const raw = sessionStorage.getItem(DISMISSED_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? new Set(parsed.map(String)) : new Set();
  } catch {
    return new Set();
  }
}

export function rememberDismissedAlertId(alertId: string): void {
  if (typeof sessionStorage === 'undefined') return;
  try {
    const ids = loadDismissedIds();
    ids.add(alertId);
    const trimmed = Array.from(ids).slice(-100);
    sessionStorage.setItem(DISMISSED_STORAGE_KEY, JSON.stringify(trimmed));
  } catch {
    // Ignore storage quota issues
  }
}

function playHeatAlertTone(): void {
  if (typeof window === 'undefined') return;
  const AudioCtx = window.AudioContext || (window as any).webkitAudioContext;
  if (!AudioCtx) return;
  try {
    const ctx = new AudioCtx();
    const now = ctx.currentTime;

    [880, 1174.66].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(freq, now + idx * 0.16);
      gain.gain.setValueAtTime(0.001, now + idx * 0.16);
      gain.gain.exponentialRampToValueAtTime(0.14, now + idx * 0.16 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.16 + 0.24);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.16);
      osc.stop(now + idx * 0.16 + 0.26);
    });

    setTimeout(() => {
      ctx.close().catch(() => {});
    }, 900);
  } catch {
    // Ignore autoplay restriction errors before user gesture
  }
}

function maybeSendDesktopNotification(alert: LivestockAlert): void {
  if (typeof window === 'undefined' || typeof Notification === 'undefined') return;
  if (Notification.permission !== 'granted') return;
  if (document.visibilityState === 'visible') return;
  try {
    new Notification(`${alert.cow_id} — ${alert.title}`, {
      body: alert.message,
      icon: '/logo.png',
      tag: alert.id,
    });
  } catch {
    // Ignore browser notification exceptions
  }
}

export function useRealtimeAlerts() {
  const {
    isDemoMode,
    soundAlertsEnabled,
    setActiveAlerts,
    upsertActiveAlert,
    removeActiveAlert,
    pushToastNotification,
  } = useAppStore();
  const token = useAuthStore((s) => s.token);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const seenAlertIdsRef = useRef<Set<string>>(loadDismissedIds());

  const handleIncomingAlert = useCallback(
    (alert: LivestockAlert, isInitialHydration = false) => {
      if (!alert || !alert.id) return;
      upsertActiveAlert(alert);

      if (seenAlertIdsRef.current.has(alert.id)) {
        return;
      }

      // On initial stream hydration, pop up active heat alerts immediately unless dismissed;
      // defer older non-heat warnings to the bell badge so initial page load stays clean.
      const isHeatAlert = alert.type === 'estrus_surge';
      seenAlertIdsRef.current.add(alert.id);
      if (isInitialHydration && !isHeatAlert && alert.severity !== 'critical') {
        return;
      }

      pushToastNotification(alert);
      if (soundAlertsEnabled && (isHeatAlert || alert.severity === 'alert' || alert.severity === 'critical')) {
        playHeatAlertTone();
      }
      if (isHeatAlert) {
        maybeSendDesktopNotification(alert);
      }
    },
    [upsertActiveAlert, pushToastNotification, soundAlertsEnabled]
  );

  useEffect(() => {
    if (isDemoMode) {
      setActiveAlerts([]);
      return;
    }

    let eventSource: EventSource | null = null;
    let isDisposed = false;

    const buildStreamUrl = () => {
      const base = getEffectiveApiBaseUrl();
      const url = `${base}/alerts/stream`;
      if (token && isAuthenticated) {
        return `${url}?token=${encodeURIComponent(token)}`;
      }
      return url;
    };

    try {
      eventSource = new EventSource(buildStreamUrl());

      eventSource.addEventListener('init', (evt: MessageEvent) => {
        if (isDisposed) return;
        try {
          const data = JSON.parse(evt.data);
          const initialList: LivestockAlert[] = Array.isArray(data?.active) ? data.active : [];
          setActiveAlerts(initialList);
          initialList.forEach((item) => handleIncomingAlert(item, true));
        } catch {
          // Ignore malformed init payload
        }
      });

      eventSource.addEventListener('alert_triggered', (evt: MessageEvent) => {
        if (isDisposed) return;
        try {
          const alert: LivestockAlert = JSON.parse(evt.data);
          handleIncomingAlert(alert, false);
        } catch {
          // Ignore malformed event payload
        }
      });

      eventSource.addEventListener('alert_resolved', (evt: MessageEvent) => {
        if (isDisposed) return;
        try {
          const data = JSON.parse(evt.data);
          if (data?.id) {
            removeActiveAlert(String(data.id));
          }
        } catch {
          // Ignore malformed event payload
        }
      });
    } catch {
      // Fallback polling below will continue delivering alerts
    }

    // Safety-net sync every 10s in case SSE reconnects across network drops
    const syncAlerts = async () => {
      if (isDisposed) return;
      try {
        const res = await alertsService.getHerdAlerts();
        if (isDisposed) return;
        const list = res.active || [];
        setActiveAlerts(list);
        list.forEach((item) => handleIncomingAlert(item, false));
      } catch {
        // Ignore transient network errors; SSE / next poll recovers automatically
      }
    };

    const pollInterval = setInterval(syncAlerts, 10000);

    return () => {
      isDisposed = true;
      clearInterval(pollInterval);
      if (eventSource) {
        eventSource.close();
      }
    };
  }, [
    isDemoMode,
    token,
    isAuthenticated,
    setActiveAlerts,
    handleIncomingAlert,
    removeActiveAlert,
  ]);
}

