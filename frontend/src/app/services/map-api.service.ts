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

export interface ImportJobFile {
  id: string;
  originalFilename: string;
  stagedPath: string;
  fileSizeBytes: number;
  fileChecksum: string;
  status: string;
  importedFeatureCount: number;
  errorMessage?: string | null;
}

export interface ImportJobResponse {
  id: string;
  status: 'queued' | 'running' | 'completed' | 'completed_with_warnings' | 'failed';
  createdAt: string;
  startedAt?: string | null;
  finishedAt?: string | null;
  requestedFileCount: number;
  importedFileCount: number;
  importedFeatureCount: number;
  warningCount: number;
  errorSummary?: string | null;
  warnings: string[];
  files: ImportJobFile[];
}

export interface CreateImportJobResponse {
  jobId: string;
  status: string;
  requestedFileCount: number;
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

  createImportJob(files: File[]): Observable<CreateImportJobResponse> {
    const formData = new FormData();
    for (const file of files) {
      formData.append('files', file, file.name);
    }
    return this.http.post<CreateImportJobResponse>(this.buildImportsUrl(), formData);
  }

  getImportJob(jobId: string): Observable<ImportJobResponse> {
    return this.http.get<ImportJobResponse>(`${this.buildImportsUrl()}/${jobId}`);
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

  private buildImportsUrl(): string {
    const host = globalThis.location?.hostname ?? 'localhost';
    return `http://${host}:8000/api/imports`;
  }
}
