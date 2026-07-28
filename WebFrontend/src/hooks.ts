import { useSearchParams } from "react-router-dom";

export function useFilters<T extends Record<string, string>>(
  defaults: T,
): [T, (key: keyof T, value: string) => void] {
  const [params, setParams] = useSearchParams();
  const values = Object.fromEntries(
    Object.entries(defaults).map(([key, fallback]) => [
      key,
      params.get(key) ?? fallback,
    ]),
  ) as T;
  const update = (key: keyof T, value: string) => {
    setParams((current) => {
      if (!value || value === defaults[key]) current.delete(String(key));
      else current.set(String(key), value);
      current.delete("cursor");
      return current;
    });
  };
  return [values, update];
}
