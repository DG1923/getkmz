import { HttpClient } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import type { Geometry } from 'geojson';
import { Observable } from 'rxjs';

export interface MapFeature {
  type: 'Feature';
  geometry: Geometry;
  properties: {
    id: string;
    name: string;
    labelText?: string | null;
    featureType: 'point' | 'line' | 'polygon';
    sourceFile?: string;
    bbox: [number, number, number, number];
    description?: string;
    attributes: Record<string, unknown>;
  };
}

export interface MapStatsResponse {
  source?: string;
  source_files?: string[];
  total_features: number;
  counts_by_type: Record<string, number>;
  bounds: [number, number, number, number];
  data_backend?: string;
}

export interface FeatureCollectionResponse {
  type: 'FeatureCollection';
  features: MapFeature[];
  meta: {
    returned: number;
    total_in_view: number;
    limit?: number;
    returned_by_type?: Record<string, number>;
    total_by_type?: Record<string, number>;
    zoom: number;
    bbox: [number, number, number, number];
    simplify_tolerance?: number;
  };
}

@Injectable({ providedIn: 'root' })
export class MapApiService {
  private readonly http = inject(HttpClient);
  private readonly baseUrl = this.buildBaseUrl();
  private readonly tilesBaseUrl = this.buildTilesBaseUrl();

  getStats(): Observable<MapStatsResponse> {
    return this.http.get<MapStatsResponse>(`${this.baseUrl}/stats`);
  }

  getFeatures(
    bbox: [number, number, number, number],
    zoom: number,
    limit?: number
  ): Observable<FeatureCollectionResponse> {
    const params: Record<string, string | number> = {
      bbox: bbox.join(','),
      zoom,
    };
    if (typeof limit === 'number') {
      params['limit'] = limit;
    }
    return this.http.get<FeatureCollectionResponse>(`${this.baseUrl}/features`, {
      params,
    });
  }

  getFeatureDetail(id: string): Observable<MapFeature> {
    return this.http.get<MapFeature>(`${this.baseUrl}/features/${id}`);
  }

  getVectorTileUrlTemplate(): string {
    return `${this.tilesBaseUrl}/public.kmz_features_tiles/{z}/{x}/{y}.pbf`;
  }

  getVectorTileSourceLayer(): string {
    return 'public.kmz_features_tiles';
  }

  private buildBaseUrl(): string {
    const host = globalThis.location?.hostname ?? 'localhost';
    return `http://${host}:8000/api/map`;
  }

  private buildTilesBaseUrl(): string {
    const host = globalThis.location?.hostname ?? 'localhost';
    return `http://${host}:7800`;
  }
}
