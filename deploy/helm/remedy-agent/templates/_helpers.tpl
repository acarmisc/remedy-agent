{{/*
Names are kept short: a mission CronJob is named <fullname>-<mission> and Kubernetes limits
CronJob names to 52 characters, so the fullname is cut to 20 and missions to 30.
*/}}
{{- define "remedy.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "remedy.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 20 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name (include "remedy.name" .) | trunc 20 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "remedy.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | quote }}
app.kubernetes.io/name: {{ include "remedy.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Selects every pod of this release. The NetworkPolicy relies on it, so do not add keys. */}}
{{- define "remedy.selectorLabels" -}}
app.kubernetes.io/name: {{ include "remedy.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "remedy.image" -}}
{{- $img := .Values.image -}}
{{- if $img.digest -}}
{{- printf "%s@%s" $img.repository $img.digest -}}
{{- else -}}
{{- printf "%s:%s" $img.repository (default (printf "%s-%s" .Chart.AppVersion $img.target) $img.tag) -}}
{{- end -}}
{{- end -}}

{{- define "remedy.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "remedy.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "remedy.hasSecrets" -}}
{{- if or .Values.keyVault.enabled .Values.secrets.keys -}}true{{- end -}}
{{- end -}}

{{- define "remedy.requireApiToken" -}}
{{- $names := .Values.secrets.keys -}}
{{- if .Values.keyVault.enabled -}}
{{- $names = list -}}
{{- range .Values.keyVault.objects -}}{{- $names = append $names .alias -}}{{- end -}}
{{- end -}}
{{- if not (has "API_TOKEN" $names) -}}
{{- fail "serve and mcp require the API_TOKEN secret: they must not run unauthenticated" -}}
{{- end -}}
{{- end -}}

{{/*
Pod template shared by missions, janitor, serve and mcp. Two containers:
  agent      secrets, private state and the scanner token. Runs as podSecurity.agentUid.
  workspace  native sidecar (initContainer with restartPolicy Always). No secrets, no state,
             no ConfigMap, no token. It runs mission commands against /work with HOME set to
             /home/sandbox, and it is the only container that executes repository code.
The containers have exactly two volumes in common: work and socket. Every other volume is
named per container: agent-tmp / sandbox-tmp, state / sandbox-home. That is what the tests check.
Expects a dict: root, component, args, restartPolicy, optional ports (name/port), probe.
*/}}
{{- define "remedy.podSpec" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
restartPolicy: {{ .restartPolicy }}
serviceAccountName: {{ include "remedy.serviceAccountName" $root }}
automountServiceAccountToken: false
shareProcessNamespace: false
terminationGracePeriodSeconds: {{ $v.jobs.terminationGracePeriodSeconds }}
{{- with $v.runtimeClassName }}
runtimeClassName: {{ . | quote }}
{{- end }}
{{- with $v.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
securityContext:
  runAsNonRoot: true
  fsGroup: {{ $v.podSecurity.fsGroup }}
  fsGroupChangePolicy: OnRootMismatch
  seccompProfile:
    type: RuntimeDefault
{{- with $v.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
initContainers:
  - name: workspace
    image: {{ include "remedy.image" $root | quote }}
    imagePullPolicy: {{ $v.image.pullPolicy }}
    restartPolicy: Always
    command:
      - tini
      - --
      - sh
      - -c
      - 'umask 0002 && exec remedy "$@"'
      - remedy-entry
    args:
      - workspace
      - --socket
      - /run/remedy/workspace.sock
      - --root
      - /work
      - --home
      - /home/sandbox
    env:
      - name: HOME
        value: /home/sandbox
      - name: REMEDY_WORK_DIR
        value: /work
    # The agent starts only after the socket exists, so its first call cannot race the sidecar.
    startupProbe:
      exec:
        command: ["sh", "-c", "test -S /run/remedy/workspace.sock"]
      periodSeconds: 2
      failureThreshold: 30
    resources:
      {{- toYaml $v.sidecar.resources | nindent 6 }}
    securityContext:
      runAsUser: {{ $v.podSecurity.sidecarUid }}
      runAsGroup: {{ $v.podSecurity.sidecarUid }}
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: ["ALL"]
    volumeMounts:
      - name: work
        mountPath: /work
      - name: socket
        mountPath: /run/remedy
      - name: sandbox-home
        mountPath: /home/sandbox
      - name: sandbox-tmp
        mountPath: /tmp
containers:
  - name: agent
    image: {{ include "remedy.image" $root | quote }}
    imagePullPolicy: {{ $v.image.pullPolicy }}
    command:
      - tini
      - --
      - sh
      - -c
      - 'umask 0002 && exec remedy "$@"'
      - remedy-entry
    args: {{ toJson .args }}
    env:
      - name: HOME
        value: /tmp
      - name: REMEDY_WORK_DIR
        value: /work
      - name: REMEDY_STATE_DIR
        value: /var/lib/remedy
      {{- if $v.keyVault.enabled }}
      {{- range $v.keyVault.objects }}
      - name: REMEDY_{{ .alias }}_FILE
        value: /etc/remedy/secrets/{{ .alias }}
      {{- end }}
      {{- else }}
      {{- range $v.secrets.keys }}
      - name: REMEDY_{{ . }}_FILE
        value: /etc/remedy/secrets/{{ . }}
      {{- end }}
      {{- end }}
      {{- with $v.telemetry.otlpEndpoint }}
      - name: OTEL_EXPORTER_OTLP_ENDPOINT
        value: {{ . | quote }}
      - name: OTEL_EXPORTER_OTLP_PROTOCOL
        value: http/protobuf
      - name: OTEL_SERVICE_NAME
        value: remedy-agent
      - name: OTEL_RESOURCE_ATTRIBUTES
        value: {{ printf "deployment.environment=%s,remedy.component=%s" ($v.telemetry.environment | default "unset") $.component | quote }}
      {{- end }}
    {{- with .ports }}
    ports:
      {{- range . }}
      - name: {{ .name }}
        containerPort: {{ .port }}
        protocol: TCP
      {{- end }}
    {{- end }}
    {{- with .probe }}
    {{- if eq . "http" }}
    readinessProbe:
      httpGet: {path: /ping, port: http}
      periodSeconds: 10
    livenessProbe:
      httpGet: {path: /ping, port: http}
      periodSeconds: 20
      failureThreshold: 3
    {{- else }}
    readinessProbe:
      tcpSocket: {port: mcp}
      periodSeconds: 10
    livenessProbe:
      tcpSocket: {port: mcp}
      periodSeconds: 20
      failureThreshold: 3
    {{- end }}
    {{- end }}
    resources:
      {{- toYaml $v.resources | nindent 6 }}
    securityContext:
      runAsUser: {{ $v.podSecurity.agentUid }}
      runAsGroup: {{ $v.podSecurity.agentUid }}
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: ["ALL"]
    volumeMounts:
      - name: work
        mountPath: /work
      - name: socket
        mountPath: /run/remedy
      - name: state
        mountPath: /var/lib/remedy
      - name: agent-tmp
        mountPath: /tmp
      - name: missions
        mountPath: /etc/remedy/missions
        readOnly: true
      {{- if $v.defaults }}
      - name: defaults
        mountPath: /etc/remedy/defaults
        readOnly: true
      {{- end }}
      {{- if include "remedy.hasSecrets" $root }}
      - name: secrets
        mountPath: /etc/remedy/secrets
        readOnly: true
      {{- end }}
volumes:
  - name: work
    emptyDir: {}
  - name: socket
    emptyDir: {}
  - name: sandbox-home
    emptyDir:
      {{- with $v.sidecar.homeSizeLimit }}
      sizeLimit: {{ . }}
      {{- else }}
      {}
      {{- end }}
  - name: sandbox-tmp
    emptyDir:
      sizeLimit: 2Gi
  - name: state
    emptyDir: {}
  - name: agent-tmp
    emptyDir:
      sizeLimit: 1Gi
  - name: missions
    configMap:
      name: {{ include "remedy.fullname" $root }}-missions
  {{- if $v.defaults }}
  - name: defaults
    configMap:
      name: {{ include "remedy.fullname" $root }}-defaults
  {{- end }}
{{- if include "remedy.hasSecrets" $root }}
  - name: secrets
    {{- if $v.keyVault.enabled }}
    csi:
      driver: secrets-store.csi.k8s.io
      readOnly: true
      volumeAttributes:
        secretProviderClass: {{ include "remedy.fullname" $root }}-kv
    {{- else }}
    secret:
      secretName: {{ required "secrets.existingSecret is required when secrets.keys is set" $v.secrets.existingSecret }}
      # 0440 (288 decimal): group-readable through fsGroup, never world-readable.
      defaultMode: 288
      items:
        {{- range $v.secrets.keys }}
        - key: {{ . }}
          path: {{ . }}
        {{- end }}
    {{- end }}
{{- end }}
{{- end -}}
