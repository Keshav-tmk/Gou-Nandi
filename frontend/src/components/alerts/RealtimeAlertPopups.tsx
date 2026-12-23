// ============================================================
// GouNandi AI — Real-Time Heat & Health Alert Popup Stack
// ============================================================

import React, { useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { Flame, AlertTriangle, Thermometer, Bell, X, CheckCircle2, ArrowRight } from 'lucide-react';
import { useAppStore } from '../../store/appStore';
import { alertsService } from '../../services/alerts';
import { rememberDismissedAlertId } from '../../hooks/useRealtimeAlerts';
import { LivestockAlert } from '../../types/alerts';

function formatTimeShort(iso: string): string {
  try {
    return new Date(iso).toLocaleTimeString([], {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  } catch {
    return '';
  }
}

export const RealtimeAlertPopups: React.FC = () => {
  const navigate = useNavigate();
  const {
    toastNotifications,
    dismissToastNotification,
    removeActiveAlert,
    setSelectedCowId,
  } = useAppStore();

  // Auto-dismiss lower-severity warnings after 14s; keep heat/critical alerts sticky until dismissed/resolved
  useEffect(() => {
    const timers: number[] = [];
    toastNotifications.forEach((alert) => {
      const isSticky =
        alert.type === 'estrus_surge' ||
        alert.severity === 'alert' ||
        alert.severity === 'critical';
      if (!isSticky) {
        const id = window.setTimeout(() => {
          rememberDismissedAlertId(alert.id);
          dismissToastNotification(alert.id);
        }, 14000);
        timers.push(id);
      }
    });
    return () => {
      timers.forEach((t) => window.clearTimeout(t));
    };
  }, [toastNotifications, dismissToastNotification]);

  if (toastNotifications.length === 0) {
    return null;
  }

  const handleDismiss = (alert: LivestockAlert) => {
    rememberDismissedAlertId(alert.id);
    dismissToastNotification(alert.id);
  };

  const handleAcknowledge = async (alert: LivestockAlert) => {
    rememberDismissedAlertId(alert.id);
    try {
      await alertsService.resolveAlert(alert.id);
    } catch {
      // Remove locally even if already cleared server-side
    }
    removeActiveAlert(alert.id);
  };

  const handleInspectCow = (alert: LivestockAlert) => {
    setSelectedCowId(alert.cow_id);
    handleDismiss(alert);
    navigate('/');
  };

  return (
    <div
      role="status"
      aria-live="assertive"
      className="fixed top-20 right-4 z-50 flex flex-col gap-3 w-[calc(100vw-2rem)] max-w-sm pointer-events-none"
    >
      {toastNotifications.map((alert) => {
        const isHeat = alert.type === 'estrus_surge';
        const isThermal = alert.type === 'thermal_fever';
        const probPct =
          typeof alert.estrus_probability === 'number'
            ? Math.round(alert.estrus_probability * 100)
            : typeof alert.score === 'number' && isHeat
              ? Math.round(alert.score * 100)
              : null;

        const containerStyle = isHeat
          ? 'border-amber-400 bg-white dark:bg-farm-darkCard ring-2 ring-amber-400/35'
          : alert.severity === 'alert' || alert.severity === 'critical'
            ? 'border-red-400 bg-white dark:bg-farm-darkCard ring-2 ring-red-400/30'
            : 'border-[#F9A825] bg-white dark:bg-farm-darkCard';

        const iconBadgeStyle = isHeat
          ? 'bg-gradient-to-br from-amber-500 to-orange-600 text-white'
          : alert.severity === 'alert' || alert.severity === 'critical'
            ? 'bg-red-600 text-white'
            : 'bg-amber-100 text-amber-800';

        const Icon = isHeat
          ? Flame
          : isThermal
            ? Thermometer
            : alert.severity === 'warning'
              ? AlertTriangle
              : Bell;

        return (
          <div
            key={alert.id}
            className={`pointer-events-auto rounded-2xl border p-4 shadow-xl transition-all duration-200 ${containerStyle}`}
          >
            <div className="flex items-start gap-3">
              <div className={`w-9 h-9 rounded-xl flex items-center justify-center shrink-0 shadow-xs ${iconBadgeStyle}`}>
                <Icon className="w-5 h-5" />
              </div>

              <div className="flex-1 min-w-0">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <span
                      className={`text-[10px] font-extrabold uppercase tracking-wider px-2 py-0.5 rounded-full ${
                        isHeat
                          ? 'bg-amber-100 text-amber-800 border border-amber-300'
                          : 'bg-red-100 text-red-700 border border-red-200'
                      }`}
                    >
                      {isHeat
                        ? alert.mount_detected
                          ? 'Standing Heat'
                          : 'Heat Activity'
                        : alert.severity.toUpperCase()}
                    </span>
                    <span className="text-[11px] font-bold font-mono text-[#263238] dark:text-white">
                      {alert.cow_id}
                    </span>
                    {probPct !== null && (
                      <span className="text-[10px] font-bold text-amber-700 dark:text-amber-300">
                        • {probPct}%
                      </span>
                    )}
                  </div>

                  <button
                    type="button"
                    onClick={() => handleDismiss(alert)}
                    aria-label="Dismiss notification"
                    className="p-1 rounded-lg text-[#607067] hover:text-[#263238] hover:bg-[#F7F9F4] dark:hover:bg-gray-800 cursor-pointer shrink-0"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>

                <h4 className="text-xs font-extrabold text-[#263238] dark:text-white mt-1 leading-snug">
                  {alert.title}
                </h4>

                <p className="text-[11px] text-[#607067] dark:text-gray-300 mt-0.5 leading-relaxed line-clamp-2">
                  {alert.message}
                </p>

                <div className="flex items-center justify-between gap-2 mt-2.5 pt-2 border-t border-[#E3E9E2] dark:border-farm-darkBorder">
                  <span className="text-[10px] text-[#607067] font-medium">
                    {formatTimeShort(alert.timestamp)}
                  </span>

                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => handleInspectCow(alert)}
                      className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] font-bold bg-[#2E7D32] text-white hover:bg-[#1B5E20] transition-colors cursor-pointer"
                    >
                      Inspect
                      <ArrowRight className="w-3 h-3" />
                    </button>
                    <button
                      type="button"
                      onClick={() => handleAcknowledge(alert)}
                      className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-[11px] font-semibold bg-[#F7F9F4] dark:bg-gray-800 text-[#263238] dark:text-gray-200 border border-[#E3E9E2] dark:border-farm-darkBorder hover:bg-[#E8F5E9] transition-colors cursor-pointer"
                    >
                      <CheckCircle2 className="w-3 h-3 text-[#2E7D32]" />
                      Ack
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
};

