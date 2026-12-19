{{- define "llm-gateway.fullname" -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "llm-gateway.labels" -}}
app.kubernetes.io/part-of: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "llm-gateway.llamacppName" -}}
{{- printf "%s-llamacpp" (include "llm-gateway.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "llm-gateway.litellmName" -}}
{{- printf "%s-litellm" (include "llm-gateway.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "llm-gateway.secretName" -}}
{{- if .Values.litellm.existingSecret -}}
{{- .Values.litellm.existingSecret -}}
{{- else -}}
{{- include "llm-gateway.litellmName" . -}}
{{- end -}}
{{- end -}}
