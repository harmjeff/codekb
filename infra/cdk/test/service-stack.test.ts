import { test } from "node:test";
import assert from "node:assert/strict";
import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { ServiceStack, ServiceStackProps } from "../src/stacks/service-stack";

// Synthesise ServiceStack with the required props. Image asset staging only
// copies the repository root; it does not call Docker or AWS.
function synth(overrides: Partial<ServiceStackProps> = {}): Template {
  const app = new cdk.App();
  const stack = new ServiceStack(app, "TestService", {
    env: { account: "111111111111", region: "us-west-2" },
    resourcePrefix: "codekb-test",
    kbBucketName: "kb-bucket",
    vectorBucketName: "vector-bucket",
    vectorIndexName: "vector-index",
    bedrockModelId: "us.anthropic.claude-sonnet-4-6",
    bedrockRegion: "us-west-2",
    bedrockMaxTokens: "4096",
    bedrockReadTimeout: "120",
    guardrailArn:
      "arn:aws:bedrock:us-west-2:111111111111:guardrail/abc123example",
    guardrailVersion: "DRAFT",
    summarizationConcurrency: 4,
    containerCount: 3,
    otelLogsExporter: "none",
    otelProtocol: "http/protobuf",
    otelServiceName: "codekb-test",
    otelCloudWatchLogStreamPrefix: "codekb-test",
    otelCloudWatchLogStreamRotationMinutes: 60,
    ...overrides,
  });
  return Template.fromStack(stack);
}

test("ServiceStack runs one Fargate service behind one load balancer", () => {
  const template = synth();
  template.resourceCountIs("AWS::ECS::Service", 1);
  template.hasResourceProperties("AWS::ECS::Service", {
    LaunchType: "FARGATE",
  });
  template.resourceCountIs("AWS::ElasticLoadBalancingV2::LoadBalancer", 1);
  template.hasResourceProperties("AWS::ElasticLoadBalancingV2::LoadBalancer", {
    Scheme: "internal",
  });
});

test("ServiceStack passes containerCount through as the desired count", () => {
  const template = synth({ containerCount: 5 });
  template.hasResourceProperties("AWS::ECS::Service", { DesiredCount: 5 });
});

test("ServiceStack keeps the task size and the container health check", () => {
  const template = synth();
  template.hasResourceProperties("AWS::ECS::TaskDefinition", {
    Family: "codekb-test-service",
    Cpu: "4096",
    Memory: "16384",
    ContainerDefinitions: Match.arrayWith([
      Match.objectLike({
        HealthCheck: Match.objectLike({
          Command: [
            "CMD-SHELL",
            "curl -f http://localhost:8000/api/health || exit 1",
          ],
        }),
      }),
    ]),
  });
});

test("ServiceStack turns the guardrail off in the container when disabled", () => {
  const environment = Match.arrayWith([
    { Name: "CODEKB_BEDROCK_GUARDRAIL_ENABLED", Value: "false" },
  ]);
  synth({ guardrailEnabled: false }).hasResourceProperties(
    "AWS::ECS::TaskDefinition",
    {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({ Environment: environment }),
      ]),
    },
  );
  // Enabled (the default) must not carry the switch.
  const enabled = synth().findResources("AWS::ECS::TaskDefinition");
  assert.ok(
    !JSON.stringify(enabled).includes("CODEKB_BEDROCK_GUARDRAIL_ENABLED"),
  );
});

test("ServiceStack keeps the CDK default VPC range when vpcCidr is unset", () => {
  synth().hasResourceProperties("AWS::EC2::VPC", { CidrBlock: "10.0.0.0/16" });
});

test("ServiceStack creates the VPC with the configured vpcCidr", () => {
  synth({ vpcCidr: "172.20.0.0/20" }).hasResourceProperties("AWS::EC2::VPC", {
    CidrBlock: "172.20.0.0/20",
  });
});

test("ServiceStack rejects an invalid vpcCidr at synth time", () => {
  for (const bad of [
    "not-a-cidr",
    "10.0.0.0",
    "10.0.0.256/16",
    "10.0.0.0/15",
    "10.0.0.0/25",
    "10.0.1.0/16",
  ]) {
    assert.throws(
      () => synth({ vpcCidr: bad }),
      /CODEKB_VPC_CIDR/,
      `expected ${bad} to be rejected`,
    );
  }
});
