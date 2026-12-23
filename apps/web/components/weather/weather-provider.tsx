"use client";

import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { fetchWeather, locateAddress, WeatherError, type CurrentWeather, type WeatherPlace } from "@/lib/weather";

type WeatherState = {
  place: WeatherPlace | null; weather: CurrentWeather | null; pending: boolean; error: string | null;
  locating: boolean; location: WeatherPlace | null; locationError: string | null; locationAccuracy: number | null;
  choose: (place: WeatherPlace) => Promise<void>; locate: () => void; cancelLocation: () => void;
  clear: () => void; refresh: () => void;
};
const Context = createContext<WeatherState | null>(null);
const PLACE_KEY = "wearmind.weather.place";

export function WeatherProvider({ children }: { children: React.ReactNode }) {
  const [place, setPlace] = useState<WeatherPlace | null>(null);
  const [weather, setWeather] = useState<CurrentWeather | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [locating, setLocating] = useState(false);
  const [location, setLocation] = useState<WeatherPlace | null>(null);
  const [locationError, setLocationError] = useState<string | null>(null);
  const [locationAccuracy, setLocationAccuracy] = useState<number | null>(null);
  const locationController = useRef<AbortController | null>(null);
  const seq = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const cancelLocation = useCallback(() => {
    locationController.current?.abort();
    setLocating(false);
    setLocation(null);
    setLocationError(null);
    setLocationAccuracy(null);
  }, []);
  const loadWeather = useCallback(async (next: WeatherPlace) => {
    const id = ++seq.current;
    controller.current?.abort();
    const abort = new AbortController(); controller.current = abort;
    setPlace(next); setWeather(null); setError(null); setPending(true);
    try { const value = await fetchWeather(next, abort.signal); if (id === seq.current) setWeather(value); }
    catch (error) { if (id === seq.current) setError(error instanceof WeatherError ? error.message : "天气获取失败，请重试或选择其他城市"); }
    finally { if (id === seq.current) setPending(false); }
  }, []);
  const choose = useCallback((next: WeatherPlace) => {
    cancelLocation();
    try {
      sessionStorage.setItem(PLACE_KEY, JSON.stringify(next));
    } catch {
      // 天气查询仍可使用，浏览器可能禁用了存储。
    }
    return loadWeather(next);
  }, [cancelLocation, loadWeather]);
  const clear = useCallback(() => {
    cancelLocation();
    try {
      sessionStorage.removeItem(PLACE_KEY);
    } catch {
      // 存储不可用时仍可清除当前页面的位置。
    }
    ++seq.current;
    controller.current?.abort();
    setPlace(null);
    setWeather(null);
    setError(null);
    setPending(false);
  }, [cancelLocation]);
  useEffect(() => {
    let cancelled = false;
    const initialSeq = seq.current;
    Promise.resolve().then(() => {
      if (cancelled || seq.current !== initialSeq) return;
      try {
        const raw = sessionStorage.getItem(PLACE_KEY);
        if (!raw) return;
        const saved: unknown = JSON.parse(raw);
        if (!saved || typeof saved !== "object") return;
        const { name, latitude, longitude } = saved as Partial<WeatherPlace>;
        if (typeof name !== "string" || !name.trim() || name.length > 320 ||
            typeof latitude !== "number" || !Number.isFinite(latitude) || Math.abs(latitude) > 90 ||
            typeof longitude !== "number" || !Number.isFinite(longitude) || Math.abs(longitude) > 180) return;
        void loadWeather({ name, latitude, longitude });
      } catch {
        // 无法读取或解析时，仍可手动选择城市。
      }
    });
    return () => { cancelled = true; };
  }, [loadWeather]);
  const locate = useCallback(() => {
    cancelLocation();
    if (!navigator.geolocation || !window.isSecureContext) {
      setLocationError("当前环境不支持定位，请手动选择城市");
      return;
    }
    const abort = new AbortController();
    locationController.current = abort;
    setLocating(true);
    // 先要一次高精度定位；桌面端只给"网络定位"时误差可能到几百公里，所以失败再退回普通定位。
    const request = (options: PositionOptions) => new Promise<GeolocationPosition>((resolve, reject) => {
      navigator.geolocation.getCurrentPosition(resolve, reject, options);
    });
    const precise = { enableHighAccuracy: true, timeout: 12000, maximumAge: 0 };
    const coarse = { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 };
    void (async () => {
      let position: GeolocationPosition;
      try {
        position = await request(precise);
      } catch (error) {
        const code = (error as GeolocationPositionError | undefined)?.code;
        if (abort.signal.aborted) return;
        if (code === 1) {
          setLocating(false);
          setLocationError("定位权限未开启，你仍可搜索或选择城市");
          return;
        }
        try {
          position = await request(coarse);
        } catch (retryError) {
          if (abort.signal.aborted) return;
          setLocating(false);
          setLocationError((retryError as GeolocationPositionError | undefined)?.code === 1
            ? "定位权限未开启，你仍可搜索或选择城市"
            : "暂时无法取得位置，请手动选择城市");
          return;
        }
      }
      if (abort.signal.aborted) return;
      try {
        const address = await locateAddress({
          name: "",
          latitude: Number(position.coords.latitude.toFixed(4)),
          longitude: Number(position.coords.longitude.toFixed(4)),
        }, abort.signal);
        if (!abort.signal.aborted) {
          setLocation(address);
          setLocationAccuracy(Number.isFinite(position.coords.accuracy) ? position.coords.accuracy : null);
        }
      } catch {
        if (!abort.signal.aborted) setLocationError("已取得定位，暂时无法解析地址。请重新定位或手动选城市。");
      } finally {
        if (!abort.signal.aborted) setLocating(false);
      }
    })();
  }, [cancelLocation]);
  useEffect(() => () => { ++seq.current; controller.current?.abort(); locationController.current?.abort(); }, []);
  useEffect(() => {
    if (!place) return;
    const timer = window.setInterval(() => { if (document.visibilityState === "visible") void loadWeather(place); }, 15 * 60 * 1000);
    return () => window.clearInterval(timer);
  }, [place, loadWeather]);
  return <Context.Provider value={{ place, weather, pending, error, locating, location, locationError, locationAccuracy, choose, locate, cancelLocation, clear, refresh: () => { if (place) void loadWeather(place); } }}>{children}</Context.Provider>;
}

export function useWeather() { const value = useContext(Context); if (!value) throw new Error("WeatherProvider missing"); return value; }
