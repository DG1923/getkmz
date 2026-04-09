import { CommonModule } from '@angular/common';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { AfterViewInit, Component, DestroyRef, OnDestroy, inject } from '@angular/core';
import * as L from 'leaflet';
import { debounceTime, of, Subject, switchMap } from 'rxjs';
import {
  CreateImportJobResponse,
  FeatureCollectionResponse,
  ImportJobResponse,
  MapApiService,
  MapFeature,
  MapStatsResponse,
} from '../services/map-api.service';

type AttributeRow = { key: string; value: string };
type MapMode = 'maplibre' | 'leaflet';
type BasemapMode = 'street' | 'satellite';
const ENABLE_MAPLIBRE = true;
const DETAIL_GEOMETRY_MIN_ZOOM = 15;
const LABEL_MIN_ZOOM: Record<MapFeature['properties']['featureType'], number> = {
  point: 17,
  line: 16,
  polygon: 15,
};
const MAPLIBRE_DETAIL_LAYER_IDS = ['kmz-polygon-fill', 'kmz-polygon-line', 'kmz-line', 'kmz-point'];
const MAPLIBRE_LABEL_LAYER_IDS = ['kmz-polygon-label', 'kmz-line-label', 'kmz-point-label'];

declare global {
  interface Window {
    maplibregl?: any;
  }
}

@Component({
  selector: 'app-map',
  standalone: true,
  imports: [CommonModule],
  templateUrl: './map.component.html',
  styleUrl: './map.component.css',
})
export class MapComponent implements AfterViewInit, OnDestroy {
  private readonly api = inject(MapApiService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly viewportChanged$ = new Subject<void>();

  private leafletMap: L.Map | null = null;
  private mapLibreMap: any = null;
  private mapLibrePopup: any = null;
  private streetLayer: L.TileLayer | null = null;
  private satelliteLayer: L.TileLayer | null = null;

  featureLayer = L.geoJSON(undefined, {
    style: (feature) => this.styleFeature(feature as GeoJSON.Feature),
    pointToLayer: (_, latlng) => L.circleMarker(latlng, { radius: 6, weight: 1.2, fillOpacity: 0.95 }),
    onEachFeature: (feature, layer) => {
      const props = (feature.properties ?? {}) as Record<string, unknown>;
      layer.bindPopup(this.buildPreviewPopup(props));
      this.bindPermanentLabel(layer, props);
      const featureId = props['id'];
      if (typeof featureId === 'string') {
        layer.on('click', () => this.openFeatureDetail(featureId, layer));
      }
    },
  });

  mapMode: MapMode = 'leaflet';
  statsText = 'Loading dataset...';
  lastResponseText = 'Waiting for map movement';
  apiDiagnostic = 'API: waiting for first call';
  frontendLogs: string[] = [];
  selectedFeature: MapFeature['properties'] | null = null;
  selectedAttributes: AttributeRow[] = [];
  basemapMode: BasemapMode = 'satellite';
  selectedUploadFiles: File[] = [];
  uploadError = '';
  uploadMessage = 'No import job running';
  importJob: ImportJobResponse | null = null;
  isUploading = false;
  private importJobPollTimer: ReturnType<typeof setTimeout> | null = null;

  ngAfterViewInit(): void {
    if (ENABLE_MAPLIBRE && this.canUseMapLibre()) {
      this.initializeMapLibre();
      this.mapMode = 'maplibre';
      this.lastResponseText = `Vector tiles enabled (detail from zoom ${DETAIL_GEOMETRY_MIN_ZOOM}+)`;
    } else {
      this.initializeLeaflet();
      this.mapMode = 'leaflet';
      if (ENABLE_MAPLIBRE) {
        this.lastResponseText = 'Leaflet fallback active (MapLibre unavailable in this browser)';
      } else {
        this.lastResponseText = 'Leaflet mode active (MapLibre feature flag disabled)';
      }
      this.setupLeafletViewportLoading();
    }

    this.loadStats();
  }

  ngOnDestroy(): void {
    if (this.leafletMap) {
      this.leafletMap.remove();
      this.leafletMap = null;
    }
    if (this.mapLibreMap) {
      this.mapLibreMap.remove();
      this.mapLibreMap = null;
      this.mapLibrePopup = null;
    }
    if (this.importJobPollTimer) {
      clearTimeout(this.importJobPollTimer);
      this.importJobPollTimer = null;
    }
  }

  private initializeMapLibre(): void {
    const maplibregl = window.maplibregl;
    if (!maplibregl) {
      throw new Error('MapLibre script not loaded');
    }

    this.mapLibreMap = new maplibregl.Map({
      container: 'map',
      style: {
        version: 8,
        glyphs: 'https://demotiles.maplibre.org/font/{fontstack}/{range}.pbf',
        sources: {
          osm: {
            type: 'raster',
            tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
            tileSize: 256,
            attribution: '&copy; OpenStreetMap contributors',
          },
          satellite: {
            type: 'raster',
            tiles: ['https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'],
            tileSize: 256,
            attribution: 'Tiles &copy; Esri',
          },
          kmz: {
            type: 'vector',
            tiles: [this.api.getVectorTileUrlTemplate()],
            minzoom: DETAIL_GEOMETRY_MIN_ZOOM,
            maxzoom: 22,
          },
        },
        layers: [
          { id: 'street-base', type: 'raster', source: 'osm', layout: { visibility: 'none' } },
          { id: 'satellite-base', type: 'raster', source: 'satellite' },
          {
            id: 'kmz-polygon-fill',
            type: 'fill',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: DETAIL_GEOMETRY_MIN_ZOOM,
            filter: ['match', ['geometry-type'], ['Polygon', 'MultiPolygon'], true, false],
            paint: {
              'fill-color': '#3b82f6',
              'fill-opacity': 0.18,
            },
          },
          {
            id: 'kmz-polygon-line',
            type: 'line',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: DETAIL_GEOMETRY_MIN_ZOOM,
            filter: ['match', ['geometry-type'], ['Polygon', 'MultiPolygon'], true, false],
            paint: {
              'line-color': '#1d4ed8',
              'line-width': 1.2,
            },
          },
          {
            id: 'kmz-line',
            type: 'line',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: DETAIL_GEOMETRY_MIN_ZOOM,
            filter: ['match', ['geometry-type'], ['LineString', 'MultiLineString'], true, false],
            paint: {
              'line-color': '#2563eb',
              'line-width': 2.0,
            },
          },
          {
            id: 'kmz-point',
            type: 'circle',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: DETAIL_GEOMETRY_MIN_ZOOM,
            filter: ['match', ['geometry-type'], ['Point', 'MultiPoint'], true, false],
            paint: {
              'circle-color': '#0f766e',
              'circle-radius': 4.5,
              'circle-stroke-color': '#064e3b',
              'circle-stroke-width': 0.8,
            },
          },
          {
            id: 'kmz-polygon-label',
            type: 'symbol',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: LABEL_MIN_ZOOM.polygon,
            filter: ['all', ['match', ['geometry-type'], ['Polygon', 'MultiPolygon'], true, false], ['has', 'label_text']],
            layout: {
              'text-field': ['get', 'label_text'],
              'text-size': 14,
              'text-allow-overlap': false,
            },
            paint: {
              'text-color': '#39ff14',
              'text-halo-color': '#000000',
              'text-halo-width': 1.5,
            },
          },
          {
            id: 'kmz-line-label',
            type: 'symbol',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: LABEL_MIN_ZOOM.line,
            filter: ['all', ['match', ['geometry-type'], ['LineString', 'MultiLineString'], true, false], ['has', 'label_text']],
            layout: {
              'symbol-placement': 'line',
              'text-field': ['get', 'label_text'],
              'text-size': 13,
              'text-allow-overlap': false,
            },
            paint: {
              'text-color': '#38e8ff',
              'text-halo-color': '#000000',
              'text-halo-width': 1.5,
            },
          },
          {
            id: 'kmz-point-label',
            type: 'symbol',
            source: 'kmz',
            'source-layer': this.api.getVectorTileSourceLayer(),
            minzoom: LABEL_MIN_ZOOM.point,
            filter: ['all', ['match', ['geometry-type'], ['Point', 'MultiPoint'], true, false], ['has', 'label_text']],
            layout: {
              'text-field': ['get', 'label_text'],
              'text-size': 14,
              'text-offset': [0, 0.8],
              'text-anchor': 'top',
              'text-allow-overlap': false,
            },
            paint: {
              'text-color': '#ff38ff',
              'text-halo-color': '#000000',
              'text-halo-width': 1.5,
            },
          },
        ],
      },
      center: [104.0177, 10.0646],
      zoom: 16,
      maxZoom: 20,
      minZoom: 2,
    });

    this.mapLibreMap.addControl(new maplibregl.NavigationControl(), 'top-right');
    this.mapLibreMap.on('load', () => {
      this.applyBasemapMode();
      this.updateMapLibreZoomState();
    });
    this.mapLibreMap.on('zoomend', () => this.updateMapLibreZoomState());
    this.mapLibreMap.on('error', (event: any) => {
      const message = event?.error?.message ?? 'unknown maplibre error';
      this.lastResponseText = `MapLibre error: ${message}`;
      this.setApiDiagnostic('tile', false, message);
    });

    const onFeatureClick = (event: any) => {
      const feature = event?.features?.[0];
      if (!feature) {
        return;
      }
      const featureId = feature.properties?.id;
      if (typeof featureId !== 'string') {
        return;
      }
      this.openFeatureDetail(featureId);
    };

    for (const layerId of [
      'kmz-polygon-fill',
      'kmz-polygon-line',
      'kmz-line',
      'kmz-point',
      'kmz-polygon-label',
      'kmz-line-label',
      'kmz-point-label',
    ]) {
      this.mapLibreMap.on('click', layerId, onFeatureClick);
      this.mapLibreMap.on('mouseenter', layerId, () => {
        this.mapLibreMap.getCanvas().style.cursor = 'pointer';
      });
      this.mapLibreMap.on('mouseleave', layerId, () => {
        this.mapLibreMap.getCanvas().style.cursor = '';
      });
    }
  }

  private initializeLeaflet(): void {
    this.leafletMap = L.map('map', { preferCanvas: true }).setView([10.0646, 104.0177], 17);

    this.streetLayer = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 20,
      attribution: '&copy; OpenStreetMap contributors',
    });

    this.satelliteLayer = L.tileLayer(
      'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
      {
        maxZoom: 20,
        attribution: 'Tiles &copy; Esri',
      }
    );

    this.applyBasemapMode();
    this.featureLayer.addTo(this.leafletMap);
  }

  private setupLeafletViewportLoading(): void {
    this.viewportChanged$
      .pipe(
        debounceTime(300),
        switchMap(() => {
          const zoom = this.leafletMap!.getZoom();
          if (zoom < DETAIL_GEOMETRY_MIN_ZOOM) {
            return of(this.emptyFeatureCollectionResponse(zoom));
          }
          return this.api.getFeatures(this.currentBbox(), zoom);
        }),
        takeUntilDestroyed(this.destroyRef)
      )
      .subscribe({
        next: (response) => {
          this.featureLayer.clearLayers();
          if (response.meta.zoom < DETAIL_GEOMETRY_MIN_ZOOM) {
            this.lastResponseText = `Leaflet fallback hidden below zoom ${DETAIL_GEOMETRY_MIN_ZOOM}; zoom in to load parcel detail`;
            this.setApiDiagnostic('features', true, `detail suppressed below zoom ${DETAIL_GEOMETRY_MIN_ZOOM}`);
            return;
          }
          this.featureLayer.addData(response as GeoJSON.FeatureCollection);
          this.lastResponseText = `Leaflet fallback: ${response.meta.returned}/${response.meta.total_in_view} features in view at zoom ${response.meta.zoom} (limit=${response.meta.limit ?? '-'})`;
          this.setApiDiagnostic('features', true, `${response.meta.returned} items (limit=${response.meta.limit ?? '-'})`);
        },
        error: (error) => {
          this.lastResponseText = `Feature request failed: ${error?.message ?? 'unknown error'}`;
          this.setApiDiagnostic('features', false, error?.message ?? 'unknown error');
        },
      });

    this.leafletMap!.on('moveend zoomend', () => this.viewportChanged$.next());
    this.viewportChanged$.next();
  }

  private loadStats(): void {
    this.api.getStats().pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: (stats: MapStatsResponse & { data_backend?: string }) => {
        const sourceLabel = stats.source_files?.join(', ') ?? stats.source ?? 'unknown source';
        const backendLabel = stats.data_backend ? ` • backend: ${stats.data_backend}` : '';
        this.statsText = `${sourceLabel} • ${stats.total_features} features • bounds: ${stats.bounds.join(', ')}${backendLabel}`;
        this.fitToBounds(stats.bounds);
        this.setApiDiagnostic('stats', true, `${stats.total_features} features`);
        this.addFrontendLog(`stats OK total=${stats.total_features} backend=${stats.data_backend ?? 'unknown'}`);
      },
      error: (error) => {
        this.statsText = `Failed to load dataset stats: ${error?.message ?? 'unknown error'}`;
        this.setApiDiagnostic('stats', false, error?.message ?? 'unknown error');
        this.addFrontendLog(`stats ERROR ${error?.message ?? 'unknown error'}`);
      },
    });
  }

  private fitToBounds(bounds: [number, number, number, number]): void {
    const [minLng, minLat, maxLng, maxLat] = bounds;
    if (this.mapMode === 'maplibre' && this.mapLibreMap) {
      this.mapLibreMap.fitBounds(
        [
          [minLng, minLat],
          [maxLng, maxLat],
        ],
        { padding: 24, duration: 0 }
      );
      return;
    }
    if (this.leafletMap) {
      this.leafletMap.fitBounds([
        [minLat, minLng],
        [maxLat, maxLng],
      ]);
    }
  }

  setBasemap(mode: BasemapMode): void {
    this.basemapMode = mode;
    this.applyBasemapMode();
  }

  onFileSelection(event: Event): void {
    const input = event.target as HTMLInputElement | null;
    const files = input?.files ? Array.from(input.files) : [];
    this.selectedUploadFiles = files.filter((file) => file.name.toLowerCase().endsWith('.kmz'));
    this.uploadError = '';
    if (files.length !== this.selectedUploadFiles.length) {
      this.uploadError = 'Only .kmz files are supported.';
    }
    this.uploadMessage = this.selectedUploadFiles.length
      ? `${this.selectedUploadFiles.length} file(s) selected`
      : 'No files selected';
  }

  clearSelectedFiles(fileInput?: HTMLInputElement): void {
    this.selectedUploadFiles = [];
    this.uploadError = '';
    this.uploadMessage = 'Selection cleared';
    if (fileInput) {
      fileInput.value = '';
    }
  }

  uploadSelectedFiles(fileInput?: HTMLInputElement): void {
    if (!this.selectedUploadFiles.length) {
      this.uploadError = 'Please choose one or more .kmz files first.';
      return;
    }

    this.isUploading = true;
    this.uploadError = '';
    this.uploadMessage = 'Uploading files...';
    this.api.createImportJob(this.selectedUploadFiles).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: (response: CreateImportJobResponse) => {
        this.isUploading = false;
        this.uploadMessage = `Import job queued: ${response.jobId}`;
        this.importJob = null;
        this.selectedUploadFiles = [];
        if (fileInput) {
          fileInput.value = '';
        }
        this.pollImportJob(response.jobId);
      },
      error: (error) => {
        this.isUploading = false;
        this.uploadError = `Upload failed: ${error?.error?.detail ?? error?.message ?? 'unknown error'}`;
      },
    });
  }

  private applyBasemapMode(): void {
    if (this.mapMode === 'maplibre' && this.mapLibreMap) {
      if (typeof this.mapLibreMap.isStyleLoaded === 'function' && !this.mapLibreMap.isStyleLoaded()) {
        return;
      }
      const streetVisibility = this.basemapMode === 'street' ? 'visible' : 'none';
      const satelliteVisibility = this.basemapMode === 'satellite' ? 'visible' : 'none';
      if (this.mapLibreMap.getLayer('street-base')) {
        this.mapLibreMap.setLayoutProperty('street-base', 'visibility', streetVisibility);
      }
      if (this.mapLibreMap.getLayer('satellite-base')) {
        this.mapLibreMap.setLayoutProperty('satellite-base', 'visibility', satelliteVisibility);
      }
      return;
    }

    if (this.leafletMap && this.streetLayer && this.satelliteLayer) {
      if (this.basemapMode === 'street') {
        if (!this.leafletMap.hasLayer(this.streetLayer)) {
          this.streetLayer.addTo(this.leafletMap);
        }
        if (this.leafletMap.hasLayer(this.satelliteLayer)) {
          this.leafletMap.removeLayer(this.satelliteLayer);
        }
      } else {
        if (!this.leafletMap.hasLayer(this.satelliteLayer)) {
          this.satelliteLayer.addTo(this.leafletMap);
        }
        if (this.leafletMap.hasLayer(this.streetLayer)) {
          this.leafletMap.removeLayer(this.streetLayer);
        }
      }
    }
  }

  private pollImportJob(jobId: string): void {
    if (this.importJobPollTimer) {
      clearTimeout(this.importJobPollTimer);
      this.importJobPollTimer = null;
    }

    this.api.getImportJob(jobId).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: (job) => {
        this.importJob = job;
        this.uploadMessage = `Import job ${job.status}`;
        if (job.status === 'completed' || job.status === 'completed_with_warnings') {
          this.refreshMapDataAfterImport();
          return;
        }
        if (job.status === 'failed') {
          this.uploadError = job.errorSummary ?? 'Import failed';
          return;
        }
        this.importJobPollTimer = setTimeout(() => this.pollImportJob(jobId), 1500);
      },
      error: (error) => {
        this.uploadError = `Polling failed: ${error?.message ?? 'unknown error'}`;
      },
    });
  }

  private refreshMapDataAfterImport(): void {
    this.loadStats();
    if (this.mapMode === 'maplibre' && this.mapLibreMap) {
      this.reloadMapLibreSource();
      return;
    }
    if (this.mapMode === 'leaflet' && this.leafletMap) {
      this.viewportChanged$.next();
    }
  }

  private reloadMapLibreSource(): void {
    if (!this.mapLibreMap) {
      return;
    }

    const center = this.mapLibreMap.getCenter();
    const zoom = this.mapLibreMap.getZoom();
    const bearing = this.mapLibreMap.getBearing();
    const pitch = this.mapLibreMap.getPitch();

    this.mapLibreMap.remove();
    this.mapLibreMap = null;
    this.mapLibrePopup = null;
    this.initializeMapLibre();
    this.mapMode = 'maplibre';
    this.mapLibreMap?.jumpTo({
      center,
      zoom,
      bearing,
      pitch,
    });
  }

  private currentBbox(): [number, number, number, number] {
    const bounds = this.leafletMap!.getBounds();
    return [bounds.getWest(), bounds.getSouth(), bounds.getEast(), bounds.getNorth()];
  }

  private emptyFeatureCollectionResponse(zoom: number): FeatureCollectionResponse {
    return {
      type: 'FeatureCollection',
      features: [],
      meta: {
        returned: 0,
        total_in_view: 0,
        limit: 0,
        zoom,
        bbox: this.currentBbox(),
      },
    };
  }

  private updateMapLibreZoomState(): void {
    if (!this.mapLibreMap) {
      return;
    }

    const zoom = this.mapLibreMap.getZoom();
    const detailVisible = zoom >= DETAIL_GEOMETRY_MIN_ZOOM;
    const visibility = detailVisible ? 'visible' : 'none';

    for (const layerId of [...MAPLIBRE_DETAIL_LAYER_IDS, ...MAPLIBRE_LABEL_LAYER_IDS]) {
      if (this.mapLibreMap.getLayer(layerId)) {
        this.mapLibreMap.setLayoutProperty(layerId, 'visibility', visibility);
      }
    }

    if (detailVisible) {
      this.lastResponseText = `Vector tiles active at zoom ${zoom.toFixed(1)}; parcel detail enabled`;
      this.setApiDiagnostic('tile', true, `detail visible from zoom ${DETAIL_GEOMETRY_MIN_ZOOM}+`);
      return;
    }

    this.lastResponseText = `Vector tiles hidden below zoom ${DETAIL_GEOMETRY_MIN_ZOOM}; zoom in to load parcel detail`;
    this.setApiDiagnostic('tile', true, `detail suppressed at zoom ${zoom.toFixed(1)}`);
  }

  private styleFeature(feature: GeoJSON.Feature): L.PathOptions {
    const type = (feature.properties as any)?.featureType;
    if (type === 'polygon') {
      return { color: '#f97316', weight: 1.5, fillOpacity: 0.08 };
    }
    if (type === 'line') {
      return { color: '#2563eb', weight: 2.8, opacity: 1 };
    }
    return { color: '#16a34a', weight: 1.6, fillOpacity: 1 };
  }

  private openFeatureDetail(id: string, leafletLayer?: L.Layer): void {
    this.api.getFeatureDetail(id).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: (feature: MapFeature) => {
        const props = feature.properties;
        this.selectedFeature = props;
        this.selectedAttributes = this.attributesToRows(props.attributes);

        if (this.mapMode === 'maplibre' && this.mapLibreMap) {
          this.openMapLibrePopup(feature);
          this.lastResponseText = `Vector tile selected: ${props.id}`;
          this.setApiDiagnostic('detail', true, props.id);
          this.addFrontendLog(`detail OK id=${props.id} type=${props.featureType}`);
          return;
        }

        if (leafletLayer && 'bindPopup' in leafletLayer) {
          (leafletLayer as any).bindPopup(this.buildDetailPopup(props)).openPopup();
        }
        this.setApiDiagnostic('detail', true, props.id);
        this.addFrontendLog(`detail OK id=${props.id} type=${props.featureType}`);
      },
      error: (error) => {
        this.lastResponseText = `Failed to load feature detail: ${error?.message ?? 'unknown error'}`;
        this.setApiDiagnostic('detail', false, error?.message ?? 'unknown error');
        this.addFrontendLog(`detail ERROR ${error?.message ?? 'unknown error'}`);
      },
    });
  }

  private openMapLibrePopup(feature: MapFeature): void {
    const maplibregl = window.maplibregl;
    if (!maplibregl || !this.mapLibreMap) {
      return;
    }
    const geometry = feature.geometry as GeoJSON.Geometry;
    let lngLat: [number, number] | null = null;

    if (geometry.type === 'Point') {
      lngLat = geometry.coordinates as [number, number];
    } else {
      const [minLng, minLat, maxLng, maxLat] = feature.properties.bbox;
      lngLat = [(minLng + maxLng) / 2, (minLat + maxLat) / 2];
    }

    if (this.mapLibrePopup) {
      this.mapLibrePopup.remove();
    }

    this.mapLibrePopup = new maplibregl.Popup({ closeButton: true, closeOnClick: true })
      .setLngLat(lngLat)
      .setHTML(this.buildDetailPopup(feature.properties))
      .addTo(this.mapLibreMap);
  }

  private buildPreviewPopup(properties: Record<string, unknown>): string {
    const name = this.escapeHtml(String(properties['name'] ?? 'Unnamed feature'));
    const featureType = this.escapeHtml(String(properties['featureType'] ?? '-'));
    const source = this.escapeHtml(String(properties['sourceFile'] ?? '-'));
    return `<strong>${name}</strong><br/>Type: ${featureType}<br/>Source: ${source}`;
  }

  private buildDetailPopup(properties: MapFeature['properties']): string {
    const rows = this.attributesToRows(properties.attributes)
      .slice(0, 8)
      .map((row) => `<tr><td>${this.escapeHtml(row.key)}</td><td>${this.escapeHtml(row.value)}</td></tr>`)
      .join('');

    const description = properties.description ? this.escapeHtml(properties.description) : 'No description';
    return `
      <strong>${this.escapeHtml(properties.name)}</strong><br/>
      Type: ${this.escapeHtml(properties.featureType)}<br/>
      Source: ${this.escapeHtml(properties.sourceFile ?? '-')}
      <br/>ID: ${this.escapeHtml(properties.id)}<br/>
      <em>${description}</em>
      <hr/>
      <table>${rows}</table>
    `;
  }

  private bindPermanentLabel(layer: L.Layer, properties: Record<string, unknown>): void {
    const labelText = this.labelTextFromProperties(properties);
    if (!labelText || !this.shouldShowLeafletLabel(properties) || !('bindTooltip' in layer)) {
      return;
    }

    (layer as L.Layer & { bindTooltip: L.Layer['bindTooltip'] }).bindTooltip(this.escapeHtml(labelText), {
      permanent: true,
      direction: 'center',
      className: `kmz-label kmz-label-${String(properties['featureType'] ?? 'unknown')}`,
      opacity: 1,
      interactive: false,
    });
  }

  private labelTextFromProperties(properties: Record<string, unknown>): string | null {
    const backendLabel = this.normalizeLabelText(properties['labelText']);
    if (backendLabel) {
      return backendLabel;
    }

    const attributes = properties['attributes'];
    if (!attributes || typeof attributes !== 'object') {
      return null;
    }
    return this.normalizeLabelText((attributes as Record<string, unknown>)['Name']);
  }

  private shouldShowLeafletLabel(properties: Record<string, unknown>): boolean {
    const featureType = properties['featureType'];
    if (featureType !== 'point' && featureType !== 'line' && featureType !== 'polygon') {
      return false;
    }
    const zoom = this.leafletMap?.getZoom();
    if (typeof zoom !== 'number') {
      return false;
    }
    return zoom >= LABEL_MIN_ZOOM[featureType];
  }

  private normalizeLabelText(value: unknown): string | null {
    if (typeof value !== 'string') {
      return null;
    }
    const label = value.trim();
    return label.length > 0 ? label : null;
  }

  private attributesToRows(attributes: Record<string, unknown>): AttributeRow[] {
    return Object.entries(attributes)
      .filter(([key]) => key !== 'geometry')
      .map(([key, value]) => ({ key, value: this.formatValue(value) }))
      .sort((a, b) => a.key.localeCompare(b.key));
  }

  private formatValue(value: unknown): string {
    if (value === null || value === undefined) {
      return '';
    }
    if (typeof value === 'string') {
      return value;
    }
    if (typeof value === 'number' || typeof value === 'boolean') {
      return String(value);
    }
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }

  private canUseMapLibre(): boolean {
    return this.supportsWebGL() && typeof window.maplibregl !== 'undefined';
  }

  private supportsWebGL(): boolean {
    try {
      const canvas = document.createElement('canvas');
      return !!(
        (window as any).WebGLRenderingContext &&
        (canvas.getContext('webgl2') || canvas.getContext('webgl') || canvas.getContext('experimental-webgl'))
      );
    } catch {
      return false;
    }
  }

  private escapeHtml(input: string): string {
    return input
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#39;');
  }

  private setApiDiagnostic(call: 'stats' | 'features' | 'detail' | 'tile', ok: boolean, message: string): void {
    const status = ok ? 'OK' : 'ERROR';
    this.apiDiagnostic = `API ${status} [${call}]: ${message}`;
  }

  private addFrontendLog(message: string): void {
    const line = `${new Date().toISOString()} ${message}`;
    this.frontendLogs = [line, ...this.frontendLogs].slice(0, 20);
    console.log('[map-debug]', line);
  }
}
