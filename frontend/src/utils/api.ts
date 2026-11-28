import axios, { InternalAxiosRequestConfig } from 'axios';
import { handleUnauthorized } from './session';

export const API_URL = import.meta.env.VITE_API_URL ?? 'http://127.0.0.1:8000';

const api = axios.create({
  baseURL: API_URL,
});

api.interceptors.request.use(
  (config: InternalAxiosRequestConfig) => {
    const token = localStorage.getItem('token');
    if (token && config.headers) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => Promise.reject(error)
);

// An expired or invalid token sends the user back to the login page instead of
// leaving every request failing. Login itself legitimately returns 401.
api.interceptors.response.use(
  (response) => response,
  (error) => {
    const url: string = error.config?.url ?? '';
    if (error.response?.status === 401 && !url.startsWith('/auth/')) {
      handleUnauthorized();
    }
    return Promise.reject(error);
  }
);

/** Turn a FastAPI error `detail` (string, or a list of validation errors) into text. */
export function formatApiError(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail.map(d => (typeof d === 'object' && d && 'msg' in d ? String((d as { msg: unknown }).msg) : String(d))).join('; ');
  }
  return '';
}

export default api;
