{{- /* KEDA asks every 15 seconds how much there is to do, and changes the number of pods. */ -}}
{{- define "scaling" }}
{{- $v := .root.Values }}
{{- $scale := .w.scale }}
{{- $root := .root }}
{{- $name := .name }}
{{- $prometheus := "http://prometheus-server.platform.svc:80" }}
---
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata:
  name: {{ .name }}
  labels: {{- include "labels" . | nindent 4 }}
spec:
  scaleTargetRef:
    name: {{ .name }}
    {{- if .w.gradual }}
    apiVersion: argoproj.io/v1alpha1
    kind: Rollout
    {{- end }}
  pollingInterval: 15
  minReplicaCount: {{ $v.autoscale.least | default $scale.least }}
  maxReplicaCount: {{ $v.autoscale.most | default $scale.most }}
  advanced:
    horizontalPodAutoscalerConfig:
      behavior:
        # Grows at once, and shrinks only when it was too big for five minutes.
        scaleDown: { stabilizationWindowSeconds: 300 }
  triggers:
    {{- with $scale.cpu }}
    - type: cpu
      metricType: Utilization
      metadata: { value: {{ . | quote }} }
    {{- end }}
    {{- range $group, $topics := $scale.lag }}
    {{- range $topics }}
    # Without a topic, a group that never handled anything would count those of everybody.
    - type: kafka
      metadata:
        # The full name: KEDA is in another namespace.
        bootstrapServers: {{ $v.settings.kafka | replace ":" (printf ".%s.svc:" $root.Release.Namespace) }}
        consumerGroup: {{ $group }}
        topic: {{ . }}
        lagThreshold: {{ $scale.messages | quote }}
        offsetResetPolicy: earliest
    {{- end }}
    {{- end }}
    {{- with $scale.requests }}
    - type: prometheus
      metadata:
        serverAddress: {{ $prometheus }}
        query: sum(rate(http_request_seconds_count{namespace="{{ $root.Release.Namespace }}",workload="{{ $name }}"}[1m]))
        threshold: {{ . | quote }}
    {{- end }}
    {{- with $scale.connections }}
    - type: prometheus
      metadata:
        serverAddress: {{ $prometheus }}
        query: sum(open_connections{namespace="{{ $root.Release.Namespace }}",workload="{{ $name }}"})
        threshold: {{ . | quote }}
    {{- end }}
{{- end }}

{{- /* 10%, 50%, then everybody. The numbers of the new pods alone decide. */ -}}
{{- define "gradual" -}}
strategy:
  canary:
    stableService: {{ .name }}
    canaryService: {{ .name }}-canary
    trafficRouting:
      plugins:
        argoproj-labs/gatewayAPI: { httpRoute: {{ .name }}, namespace: {{ .root.Release.Namespace }} }
    analysis:
      startingStep: 1
      templates: [{ templateName: {{ .name }} }]
      args: [{ name: version, valueFrom: { podTemplateHashValue: Latest } }]
    steps:
      - setWeight: 10
      - pause: { duration: {{ .root.Values.gradual.pause }} }
      - setWeight: 50
      - pause: { duration: {{ .root.Values.gradual.pause }} }
{{- end }}
