{{- define "labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/part-of: frikkinwave
frikkinwave/service: {{ .root.Values.service }}
{{- end }}

{{- /* Settings that every workload of the service gets. direct skips PgBouncer. */ -}}
{{- define "env" -}}
{{- $v := .root.Values }}
{{- if $v.database }}
{{- $db := get $v.databases $v.database }}
- name: DB_PASSWORD
  valueFrom: { secretKeyRef: { name: {{ $v.service }}, key: DB_PASSWORD } }
{{- if .direct }}
- name: {{ .direct }}
  value: postgresql://{{ $v.service }}:$(DB_PASSWORD)@{{ $db.host }}:{{ $db.port }}/{{ $v.service }}
{{- else }}
- name: DATABASE_URL
  value: postgresql://{{ $v.service }}:$(DB_PASSWORD)@pgbouncer-{{ $v.database }}:6432/{{ $v.service }}
{{- end }}
{{- end }}
{{- /* A migration needs its database and nothing else. */ -}}
{{- if ne (.direct | default "") "MIGRATION_DATABASE_URL" }}
{{- range $name, $value := merge (dict) (.env | default dict) $v.env }}
- name: {{ $name }}
  value: {{ tpl (toString $value) $.root | quote }}
{{- end }}
{{- range $v.secretEnv }}
- name: {{ . }}
  valueFrom: { secretKeyRef: { name: {{ $v.service }}, key: {{ . }} } }
{{- end }}
{{- end }}
{{- end }}

{{- define "podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end }}

{{- define "files" -}}
{{- if .Values.secretFiles }}
volumeMounts:
  {{- range $key, $file := .Values.secretFiles }}
  - { name: files, mountPath: {{ $file }}, subPath: {{ $key }}, readOnly: true }
  {{- end }}
{{- end }}
{{- end }}

{{- define "volumes" -}}
{{- if .Values.secretFiles }}
volumes:
  - name: files
    secret: { secretName: {{ .Values.service }}, defaultMode: 0440 }
{{- end }}
{{- end }}
