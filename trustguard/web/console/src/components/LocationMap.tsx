import { useEffect, useRef } from "react";
import L from "leaflet";

export type Point = { lat: number; lon: number; label: string; current?: boolean; fraud?: boolean };

// Recent transaction locations for one member. Circle markers only (no image assets), joined in
// time order so impossible travel is visible at a glance. Tiles come from OpenStreetMap; with no
// network the markers and path still render on a blank background.
export default function LocationMap({ points }: { points: Point[] }) {
  const el = useRef<HTMLDivElement>(null);
  const map = useRef<L.Map | null>(null);
  useEffect(() => {
    if (!el.current) return;
    if (!map.current) {
      map.current = L.map(el.current, { scrollWheelZoom: false, attributionControl: true });
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 18, attribution: "© OpenStreetMap contributors",
      }).addTo(map.current);
    }
    const m = map.current;
    const layer = L.layerGroup().addTo(m);
    const pts = points.filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon));
    if (pts.length > 1) {
      L.polyline(pts.map((p) => [p.lat, p.lon] as [number, number]), { color: "#64748B", weight: 1.5, dashArray: "4 4" }).addTo(layer);
    }
    pts.forEach((p) => {
      L.circleMarker([p.lat, p.lon], {
        radius: p.current ? 10 : 6, weight: p.current ? 3 : 1.5,
        color: p.current ? "#9F1239" : p.fraud ? "#C2410C" : "#0E7490",
        fillColor: p.current ? "#F43F5E" : p.fraud ? "#FB923C" : "#5EEAD4", fillOpacity: 0.85,
      }).bindTooltip(p.label).addTo(layer);
    });
    if (pts.length) m.fitBounds(L.latLngBounds(pts.map((p) => [p.lat, p.lon] as [number, number])).pad(0.3), { maxZoom: 11 });
    else m.setView([39.74, -75.55], 8);
    return () => { layer.remove(); };
  }, [points]);
  useEffect(() => () => { map.current?.remove(); map.current = null; }, []);
  return <div ref={el} role="img" aria-label="Map of this member's recent transaction locations" className="h-72 w-full rounded-lg border border-line bg-slate-100 z-0" />;
}
