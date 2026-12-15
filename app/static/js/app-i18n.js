// Shared client i18n runtime for DeadHook.
// Reads server-rendered config and catalog data without browser storage or navigator.language.
// Exposes window.DeadHookI18n, window.dhT, and window.dhTn.
(function (root) {
    'use strict';

    var SUPPORTED_LOCALES = ['en', 'es', 'fr', 'nl'];
    var BCP47_MAP = {
        en: 'en-US',
        es: 'es-ES',
        fr: 'fr-FR',
        nl: 'nl-NL',
    };

    function readConfigElement() {
        if (typeof document === 'undefined' || typeof document.getElementById !== 'function') {
            return {};
        }
        var el = document.getElementById('dh-i18n-config');
        if (!el || !el.textContent) {
            return {};
        }
        try {
            var parsed = JSON.parse(el.textContent);
            return (parsed && typeof parsed === 'object') ? parsed : {};
        } catch (_err) {
            return {};
        }
    }

    function normalizeLocale(raw) {
        if (typeof raw !== 'string') return 'en';
        var lower = raw.trim().toLowerCase();
        return SUPPORTED_LOCALES.indexOf(lower) !== -1 ? lower : 'en';
    }

    var config = readConfigElement();
    var globalBundle = (root && root.__DH_I18N__ && typeof root.__DH_I18N__ === 'object')
        ? root.__DH_I18N__
        : {};

    var locale = normalizeLocale(config.locale || globalBundle.locale || 'en');
    var bcp47 = BCP47_MAP[locale] || 'en-US';

    // Merge catalog entries from the config island and the compiled bundle.
    var catalog = {};
    var configMessages = config.messages || config.catalog || config.strings;
    if (configMessages && typeof configMessages === 'object') {
        Object.keys(configMessages).forEach(function (k) {
            catalog[k] = configMessages[k];
        });
    }
    Object.keys(globalBundle).forEach(function (k) {
        if (k !== 'locale' && k !== 'bcp47') {
            catalog[k] = globalBundle[k];
        }
    });

    // Cache Intl formatters by option key to avoid repeated instantiation cost.
    var numberFormatCache = new Map();
    var dateTimeFormatCache = new Map();
    var defaultNumberFormat = null;
    var defaultRelativeFormat = null;
    var defaultPluralRules = null;

    function getNumberFormat(options) {
        if (!options) {
            if (!defaultNumberFormat) {
                try {
                    defaultNumberFormat = new Intl.NumberFormat(bcp47, { useGrouping: 'always' });
                } catch (_err) {
                    defaultNumberFormat = new Intl.NumberFormat(bcp47, { useGrouping: true });
                }
            }
            return defaultNumberFormat;
        }
        var cacheKey = JSON.stringify(options);
        if (numberFormatCache.has(cacheKey)) {
            return numberFormatCache.get(cacheKey);
        }
        var merged = Object.assign({ useGrouping: 'always' }, options);
        var fmt;
        try {
            fmt = new Intl.NumberFormat(bcp47, merged);
        } catch (_err) {
            merged.useGrouping = true;
            fmt = new Intl.NumberFormat(bcp47, merged);
        }
        numberFormatCache.set(cacheKey, fmt);
        return fmt;
    }

    function getDateTimeFormat(options) {
        var opts = options || { dateStyle: 'medium', timeStyle: 'short' };
        var cacheKey = JSON.stringify(opts);
        if (dateTimeFormatCache.has(cacheKey)) {
            return dateTimeFormatCache.get(cacheKey);
        }
        var fmt = new Intl.DateTimeFormat(bcp47, opts);
        dateTimeFormatCache.set(cacheKey, fmt);
        return fmt;
    }

    function getRelativeTimeFormat() {
        if (!defaultRelativeFormat) {
            defaultRelativeFormat = new Intl.RelativeTimeFormat(bcp47, {
                style: 'short',
                numeric: 'auto',
            });
        }
        return defaultRelativeFormat;
    }

    function getPluralRules() {
        if (!defaultPluralRules) {
            defaultPluralRules = new Intl.PluralRules(bcp47);
        }
        return defaultPluralRules;
    }

    function interpolate(template, vars) {
        if (typeof template !== 'string') return '';
        if (!vars || typeof vars !== 'object') return template;
        return template.replace(/\{([a-zA-Z0-9_]+)\}/g, function (match, name) {
            if (Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null) {
                return String(vars[name]);
            }
            return match;
        });
    }

    function t(key, vars, fallback) {
        var raw = Object.prototype.hasOwnProperty.call(catalog, key) ? catalog[key] : undefined;
        var template = (typeof raw === 'string')
            ? raw
            : (typeof fallback === 'string' ? fallback : String(key || ''));
        return interpolate(template, vars);
    }

    function tn(key, count, vars, fallback) {
        var numericCount = Number(count);
        var safeCount = Number.isFinite(numericCount) ? numericCount : 0;
        var category = 'other';
        try {
            category = getPluralRules().select(safeCount);
        } catch (_err) {
            category = safeCount === 1 ? 'one' : 'other';
        }

        var template;
        var direct = Object.prototype.hasOwnProperty.call(catalog, key) ? catalog[key] : undefined;
        if (direct && typeof direct === 'object') {
            template = direct[category] || direct.other || direct.one;
        } else {
            var catKey = key + '.' + category;
            var otherKey = key + '.other';
            var oneKey = key + '.one';
            if (typeof catalog[catKey] === 'string') {
                template = catalog[catKey];
            } else if (typeof catalog[otherKey] === 'string') {
                template = catalog[otherKey];
            } else if (typeof catalog[oneKey] === 'string') {
                template = catalog[oneKey];
            }
        }

        if (typeof template !== 'string') {
            if (fallback && typeof fallback === 'object') {
                template = fallback[category] || fallback.other || fallback.one || String(key || '');
            } else if (typeof fallback === 'string') {
                template = fallback;
            } else {
                template = String(key || '');
            }
        }

        var mergedVars = Object.assign({ count: safeCount }, vars || {});
        return interpolate(template, mergedVars);
    }

    function formatNumber(value, options) {
        var num = Number(value);
        if (!Number.isFinite(num)) {
            return value === null || value === undefined ? '' : String(value);
        }
        return getNumberFormat(options).format(num);
    }

    function formatPercent(value, options) {
        var num = Number(value);
        if (!Number.isFinite(num)) {
            return value === null || value === undefined ? '' : String(value);
        }
        var opts = Object.assign({ style: 'percent', maximumFractionDigits: 1 }, options || {});
        var isRatio = Boolean(opts.isRatio);
        delete opts.isRatio;
        var ratio = isRatio ? num : (num / 100);
        return getNumberFormat(opts).format(ratio);
    }

    function formatMs(value) {
        var num = Number(value);
        if (!Number.isFinite(num)) {
            return value === null || value === undefined ? '' : String(value);
        }
        return formatNumber(Math.round(num)) + ' ms';
    }

    function formatCurrency(amount, currency, options) {
        var num = Number(amount);
        if (!Number.isFinite(num)) {
            return amount === null || amount === undefined ? '' : String(amount);
        }
        var opts = Object.assign({
            style: 'currency',
            currency: currency || 'USD',
        }, options || {});
        return getNumberFormat(opts).format(num);
    }

    function parseTimestamp(input) {
        if (input instanceof Date) {
            return input.getTime();
        }
        if (typeof input === 'number') {
            return Number.isFinite(input) ? input : NaN;
        }
        if (!input) return NaN;
        var trimmed = String(input).trim().replace(' ', 'T');
        var normalized = (trimmed.endsWith('Z') || /[+-]\d{2}:\d{2}$/.test(trimmed))
            ? trimmed
            : (trimmed + 'Z');
        return Date.parse(normalized);
    }

    function formatDateTime(input, options) {
        var ts = parseTimestamp(input);
        if (Number.isNaN(ts)) {
            return input === null || input === undefined ? '' : String(input);
        }
        return getDateTimeFormat(options).format(new Date(ts));
    }

    function formatRelativeTime(input, nowMs) {
        var ts = parseTimestamp(input);
        if (Number.isNaN(ts)) {
            return input === null || input === undefined ? '' : String(input);
        }
        var now = typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now();
        var diffSec = Math.round((ts - now) / 1000);
        if (Math.abs(diffSec) < 5) {
            var justNow = t('client_app.dashboard.time_just_now', null, '');
            if (!justNow) {
                justNow = t('client_public.time_just_now', null, 'just now');
            }
            return justNow;
        }
        var rtf = getRelativeTimeFormat();
        var absSec = Math.abs(diffSec);
        if (absSec < 60) {
            return rtf.format(diffSec, 'second');
        }
        if (absSec < 3600) {
            return rtf.format(Math.trunc(diffSec / 60), 'minute');
        }
        if (absSec < 86400) {
            return rtf.format(Math.trunc(diffSec / 3600), 'hour');
        }
        return rtf.format(Math.trunc(diffSec / 86400), 'day');
    }

    function getLocaleHomeUrl() {
        return locale === 'en' ? '/' : ('/' + locale);
    }

    function hydrateTimeElements(scope) {
        var target = (scope && typeof scope.querySelectorAll === 'function')
            ? scope
            : (typeof document !== 'undefined' ? document : null);
        if (!target) return;

        target.querySelectorAll('[data-dh-time]').forEach(function (el) {
            var raw = el.getAttribute('datetime') || el.getAttribute('data-dh-time');
            if (!raw) return;
            var mode = el.getAttribute('data-dh-time-mode') || 'datetime';
            if (mode === 'relative') {
                el.textContent = formatRelativeTime(raw);
            } else if (mode === 'date') {
                el.textContent = formatDateTime(raw, { dateStyle: 'medium' });
            } else if (mode === 'time') {
                el.textContent = formatDateTime(raw, { timeStyle: 'medium' });
            } else {
                el.textContent = formatDateTime(raw);
            }
        });
    }

    var api = {
        locale: locale,
        bcp47: bcp47,
        t: t,
        tn: tn,
        formatNumber: formatNumber,
        formatPercent: formatPercent,
        formatMs: formatMs,
        formatCurrency: formatCurrency,
        formatDateTime: formatDateTime,
        formatRelativeTime: formatRelativeTime,
        getLocaleHomeUrl: getLocaleHomeUrl,
        hydrateTimeElements: hydrateTimeElements,
    };

    if (root) {
        root.DeadHookI18n = api;
        root.dhT = t;
        root.dhTn = tn;
    }
})(typeof window !== 'undefined' ? window : this);
