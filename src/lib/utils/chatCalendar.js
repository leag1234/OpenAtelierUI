// SPDX-License-Identifier: BSD-3-Clause

const DAY_MS = 86_400_000;

// Project local calendar dates onto UTC so short and long DST days count once.
const calendarDay = (date) => Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / DAY_MS;

export const chatCalendarDayOffset = (date, now) => calendarDay(date) - calendarDay(now);

export const formatChatDay = (timestamp, locale, now = new Date()) => {
	if (!Number.isFinite(timestamp)) return '';
	const offset = chatCalendarDayOffset(new Date(timestamp * 1000), now);
	if (!Number.isFinite(offset)) return '';
	return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(Math.min(0, offset), 'day');
};
