'use client'

import * as maplibregl from 'maplibre-gl'
import { useEffect, useRef } from 'react'
import { money } from '@/lib/format'
import type { Area, Destination, Item } from '@/lib/types'

// OpenFreeMap: free OpenStreetMap vector tiles, no key or account needed.
const STYLE = {
  light: 'https://tiles.openfreemap.org/styles/positron',
  dark: 'https://tiles.openfreemap.org/styles/dark',
}
const LONDON: [number, number] = [-0.1276, 51.5072]
// Copied from node_modules by the postinstall script; MapLibre can't find it inside the bundle.
maplibregl.setWorkerUrl('/maplibre-gl-worker.mjs')

function circle([lng, lat]: [number, number], radiusM: number): [number, number][] {
  const pts: [number, number][] = []
  const dLat = radiusM / 111_320
  const dLng = dLat / Math.cos((lat * Math.PI) / 180)
  for (let i = 0; i <= 64; i++) {
    const t = (i / 64) * 2 * Math.PI
    pts.push([lng + dLng * Math.cos(t), lat + dLat * Math.sin(t)])
  }
  return pts
}

function areasGeoJSON(areas: Area[]): GeoJSON.FeatureCollection {
  const rings = areas.flatMap((a) =>
    a.polygon ? [a.polygon] : a.center && a.radius_m ? [circle(a.center, a.radius_m)] : [])
  return {
    type: 'FeatureCollection',
    features: rings.map((ring) => ({ type: 'Feature', properties: {}, geometry: { type: 'Polygon', coordinates: [ring] } })),
  }
}

export default function MatchMap({ items, areas, places, selected, hovered, shortlisted, onSelect }: {
  items: Item[]; areas: Area[]; places: Destination[]; selected: string | null; hovered: string | null
  shortlisted: boolean
  onSelect: (id: string) => void
}) {
  const box = useRef<HTMLDivElement>(null)
  const map = useRef<maplibregl.Map | null>(null)
  const pins = useRef(new Map<string, { marker: maplibregl.Marker; el: HTMLButtonElement }>())
  const onSelectRef = useRef(onSelect)
  onSelectRef.current = onSelect
  const areasRef = useRef(areas)
  areasRef.current = areas
  const bounds = useRef<maplibregl.LngLatBounds | null>(null)
  const fitPending = useRef(false)

  function fit() {
    const m = map.current
    if (!m || !bounds.current || bounds.current.isEmpty()) return
    if (box.current!.clientWidth === 0) { fitPending.current = true; return }
    m.fitBounds(bounds.current, { padding: 60, maxZoom: 14, duration: 0 })
    fitPending.current = false
  }

  // Create the map once; follow the system light/dark setting.
  useEffect(() => {
    const dark = matchMedia('(prefers-color-scheme: dark)')
    const m = new maplibregl.Map({
      container: box.current!, style: dark.matches ? STYLE.dark : STYLE.light, center: LONDON, zoom: 10.5,
      attributionControl: { compact: true }, cooperativeGestures: false,
    })
    m.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right')
    const addAreas = () => {
      if (m.getSource('areas')) return
      m.addSource('areas', { type: 'geojson', data: areasGeoJSON(areasRef.current) })
      m.addLayer({ id: 'areas-fill', type: 'fill', source: 'areas', paint: { 'fill-color': '#1F4FB8', 'fill-opacity': 0.06 } })
      m.addLayer({ id: 'areas-line', type: 'line', source: 'areas',
        paint: { 'line-color': '#1F4FB8', 'line-width': 1.5, 'line-dasharray': [3, 2], 'line-opacity': 0.7 } })
    }
    m.on('style.load', addAreas)
    // The map is display:none on phones until "Show map"; resize and re-frame when it gets a real size.
    let lastWidth = box.current!.clientWidth
    const ro = new ResizeObserver(() => {
      const width = box.current!.clientWidth
      m.resize()
      if (width > 0 && (fitPending.current || lastWidth === 0)) fit()
      lastWidth = width
    })
    ro.observe(box.current!)
    const onScheme = () => m.setStyle(dark.matches ? STYLE.dark : STYLE.light)
    dark.addEventListener('change', onScheme)
    map.current = m
    return () => { ro.disconnect(); dark.removeEventListener('change', onScheme); m.remove(); map.current = null }
  }, [])

  // Pins for the listings in the current tab; refit the view when the set of places changes.
  const idsKey = items.map((i) => i.id).join(',')
  const placesKey = JSON.stringify(places)
  useEffect(() => {
    const m = map.current
    if (!m) return
    for (const { marker } of pins.current.values()) marker.remove()
    pins.current.clear()
    const b = new maplibregl.LngLatBounds()
    for (const item of items) {
      if (item.lat == null || item.lng == null) continue
      const el = document.createElement('button')
      el.type = 'button'
      el.className = item.locationApprox ? 'pin pin-approx' : 'pin'
      el.textContent = money(item.pricePcm)
      el.setAttribute('aria-label', `${money(item.pricePcm)} pcm: ${item.address ?? item.title}${item.locationApprox ? ' (approximate location)' : ''}`)
      el.addEventListener('click', (e) => { e.stopPropagation(); onSelectRef.current(item.id) })
      const marker = new maplibregl.Marker({ element: el, anchor: 'bottom' }).setLngLat([item.lng, item.lat]).addTo(m)
      pins.current.set(item.id, { marker, el })
      b.extend([item.lng, item.lat])
    }
    if (!b.isEmpty()) for (const p of places) b.extend([p.lng, p.lat])  // keep commute places in view too
    bounds.current = b
    fit()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [idsKey, placesKey])

  // The profile's commute places, drawn as fixed labels so you can see the journeys in context.
  useEffect(() => {
    const m = map.current
    if (!m) return
    const markers = places.map((p) => {
      const el = document.createElement('div')
      el.className = 'place'
      el.textContent = p.label
      return new maplibregl.Marker({ element: el, anchor: 'bottom' }).setLngLat([p.lng, p.lat]).addTo(m)
    })
    return () => markers.forEach((mk) => mk.remove())
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [placesKey])

  useEffect(() => {
    for (const [id, { el }] of pins.current) {
      el.classList.toggle('pin-selected', id === selected)
      el.classList.toggle('pin-hovered', id === hovered)
      el.classList.toggle('pin-shortlisted', shortlisted)
    }
    const pin = selected ? pins.current.get(selected) : undefined
    if (pin && map.current && !map.current.getBounds().contains(pin.marker.getLngLat())) {
      map.current.easeTo({ center: pin.marker.getLngLat() })
    }
  }, [selected, hovered, shortlisted, idsKey])

  return <div ref={box} className="map" />
}
