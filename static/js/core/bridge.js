// Only unmigrated classic scripts and inline handlers consume this bridge.
import { api, configureApi } from './api.js';
import { state } from './state.js';
import { smsText } from './i18n.js';
import { downloadBlob, downloadCsvExport } from './download.js';
import * as format from './format.js';

Object.assign(window, { api, configureApi, state, smsText, downloadBlob, downloadCsvExport, ...format });
